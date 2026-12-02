"""原版线上策略意图：固定信号输入、独立ctx，实际归属由ASA拥有。"""
from __future__ import annotations
from dataclasses import asdict
from datetime import date,datetime,timedelta,timezone
from decimal import Decimal, InvalidOperation
from fractions import Fraction
import json,math,re,time
from .execution_strategy import StrategyBinding,TargetQuoteUnavailable,_need,register_main_minute
from .execution_facts import canonical_raw_price
from .strategy_state import SharedStrategyState, StrategyStateRecord
from .original_signal_runtime import OriginalSignalConfig,OriginalSignalWorker,_sha
from .profile_facts import configured_etf_mapping,configured_native_facts,digest,quote_value,common_prices,allocation_projection

ORIGINAL_PROFILE='guanheng.original-live-cta.v1'
ORIGINAL_STRATEGY_ID='resonance-original-wt-351f9d5-stable'
ORIGINAL_LIVE_VERSION='0.2.0a1'
CONFIRM_LIVE_ID='resonance-kc50-pullback-confirm'
CONFIRM_LIVE_VERSION='0.3.0a1'
INTENT_STATE=StrategyStateRecord('guanheng.original-live-intent.v1', frozenset({'sequence'}))


def initial_capital(parameters):
    """实例明确的初始CNY金额，沿分账的分级精度。"""
    from .account_allocation import _money
    text = parameters.get('initial_capital_cny')
    _need(type(text) is str, 'original_live_capital')
    try:
        cash = Decimal(text)
    except InvalidOperation:
        raise ValueError('original_live_capital') from None
    _need(_money(cash) > 0, 'original_live_capital')
    return cash


class OriginalLiveStrategy:
    """自身只保存策略意图；不发命令、不复制账户P、不维护资金或成交账本。"""
    def __init__(self,item,publish,configuration,native,*,deadline,code_identity,allocation,signals=None):
        from guanheng_strategy_original.reference import DEFAULT_CODES
        p=item['parameters']['python_strategy'];required={'schema','strategy_version','main_symbol','price_policy','timing_policy','activation_mode',
            'initial_capital_cny','state_mode','signal_source','quote_max_age_seconds','evaluation_seconds','broker_max_age_seconds'}
        self.version = p.get('strategy_version')
        _need(self.version in (ORIGINAL_LIVE_VERSION, CONFIRM_LIVE_VERSION), 'original_live_profile')
        self.confirmation = self.version == CONFIRM_LIVE_VERSION
        allowed = {'shared_account'} if self.confirmation else {'shared_account','execution_symbol_589680'}
        allowed.add('execution_securities')
        _need(type(p)is dict and required<=set(p)<=required|allowed and p['schema']==ORIGINAL_PROFILE,
              'original_live_profile')
        _need(p['price_policy'] in ('executor-price','signal-close-cap') and p['timing_policy']=='next-session-first-schedule'
              and p['activation_mode']=='signals-from-activation'
              and p['state_mode'] in ('new','resume'),'original_live_model')
        for k,maximum in (('quote_max_age_seconds',3600),('broker_max_age_seconds',3600),('evaluation_seconds',5)):
            _need(type(p[k])in(int,float) and math.isfinite(p[k]) and 0<p[k]<=maximum,'original_live_budget')
        if 'shared_account' in p:
            shared=p['shared_account'];_need(type(shared)is dict and set(shared)=={'path','sha256'},'shared_account_binding')
            from .original_signal_runtime import _path
            _path(shared['path']);_sha(shared['sha256'])
        _need(allocation is not None,'shared_allocation_required')
        self.initial_capital_cny = initial_capital(p)
        self.start_deadline=deadline
        self.id=item['id'];self.publish=publish;self.allocation=allocation;self.parameters=dict(p);self.codes=tuple(DEFAULT_CODES)
        if self.confirmation:
            from guanheng_strategy_original.kc50_confirmation import CODES
            self.codes = CODES
        substitutions = {}
        if 'execution_symbol_589680' in p:
            execution_symbol=p['execution_symbol_589680']
            _need(type(execution_symbol) is str and re.fullmatch(r'SSE\.ETF\.[0-9]{6}',execution_symbol)
                  and p['price_policy']=='executor-price','original_execution_symbol')
            substitutions['589680'] = execution_symbol
        self.mapping = configured_etf_mapping(native, self.codes, substitutions)
        # 实际账本使用执行证券，信号状态仍使用原六位代码。
        self.analysis_codes={symbol:code for code,symbol in self.mapping.items()}
        self.reads=self.targets=tuple(sorted(self.mapping.values()));self.main=p['main_symbol'];_need(self.main in self.reads,'main_symbol')
        if 'execution_securities' in p:
            declared = p['execution_securities']
            _need(type(declared) is list and all(type(code) is str for code in declared)
                  and tuple(sorted(declared)) == self.targets, 'original_execution_securities')
        _,frozen,self.ticks=configured_native_facts(configuration,native,self.mapping,deadline=deadline)
        self._fees=json.loads(frozen['fees'].decode('utf-8')) if isinstance(frozen,dict) and 'fees' in frozen else {}
        self.signals=signals or OriginalSignalWorker(OriginalSignalConfig.from_dict(p['signal_source']),confirmation=self.confirmation)
        self.seconds=p['evaluation_seconds'];self.max_age=p['broker_max_age_seconds'];self.capital_reader=None;self.participants={}
        self.execution_enabled=native['trader']['writes_enabled'];_need(type(self.execution_enabled)is bool,'execution_permission')
        model = dict(strategy_id=self.id, strategy_version=self.version,
                     parameters={k:v for k,v in p.items() if k!='state_mode'}, mapping=self.mapping)
        self.identity=INTENT_STATE.model_identity(model);self.initialized=False;self.sequence=0
        from .execution_recovery import strategy_state_mode
        try:
            self.state_mode = strategy_state_mode(native, self.id, deadline=deadline) or p['state_mode']
        except Exception as error:
            error.strategy_id = self.id  # 来源为已校验的当前策略声明。
            code = str(error)
            error.recovery_check = code if code in (
                'recovery_missing_strategy_state', 'recovery_strategy_userdata_digest',
                'recovery_strategy_targets_required',
            ) else 'recovery_strategy_state_unavailable'
            raise
        if self.state_mode=='resume' and getattr(configuration,'recovery_mode',None)=='resume_reconciled':
            from .execution_recovery import load_transition,state_origin_configuration
            load_transition(native)  # 部署真实性与状态模型分别核验，维护代码升级不迁移业务记录。
            previous=state_origin_configuration(native,deadline=deadline)
            prior=next((row for row in previous['strategies'] if row['id']==self.id),None)
            _need(prior is not None,'original_previous_profile_required')
            old=prior['parameters']['python_strategy']
            _need({k:v for k,v in old.items() if k!='state_mode'}=={k:v for k,v in p.items() if k!='state_mode'},'original_model_transition')
        self._buys=set();self._sells=set();self._plan=None;self._last_date=None;self._last_source=None
        self._intent_known_at=None;self._intent_prices={};self._consumed_sha=None;self._consumed_codes={};self._announced=False
        self._atr_state={}
        self._consumed_routes = {}
        self.recovery_state = SharedStrategyState(INTENT_STATE, allocation, self.id)

    def _fee_bound(self,code,quantity,price,*,side):
        """按已核原生费率表计算单笔买卖手续费保守上界；无费率表时返回零以兼容无费夹具。"""
        if quantity<=0:return Fraction(0)
        rule=self._fees.get(self.mapping[code].rsplit('.',1)[0])
        if not rule:return Fraction(0)
        rate=(Fraction(repr(float(rule.get('open',0)))) if side=='buy'
              else max(Fraction(repr(float(rule.get(k,0)))) for k in ('close','closetoday')))
        commission=rate*quantity*(1 if rule['byvolume'] else price)
        if rate>0 and rule.get('minfee'):
            commission=max(commission,Fraction(repr(float(rule['minfee']))))
        return commission

    def _planning_buy_price(self,code,market_price,intent_prices):
        """存在signal-close-cap买入上界时，不低于上限价估算买入成本。"""
        if self.parameters['price_policy']=='signal-close-cap':
            raw=intent_prices.get(code)
            if raw is not None:
                ratio=canonical_raw_price(raw,self.ticks[self.mapping[code]])
                return max(market_price,ratio)
        return market_price

    def _buy_unit_cost(self,code,buy_price):
        """含开仓手续费的每股保守资金占用估算，用于多标的目标比例分配。"""
        rule=self._fees.get(self.mapping[code].rsplit('.',1)[0])
        if not rule:return buy_price
        rate=Fraction(repr(float(rule.get('open',0))))
        return buy_price+rate if rule['byvolume'] else buy_price*(1+rate)

    def _buy_lot_cost(self,code,quantity,buy_price):
        """买入指定份数的全额占用估算（含手续费与最低收费下限）。"""
        if quantity<=0:return Fraction(0)
        return quantity*buy_price+self._fee_bound(code,quantity,buy_price,side='buy')

    def binding(self):return StrategyBinding(self.id,self.main,self.reads,self.targets if self.execution_enabled else (),self.callback,native_config_abi=2)

    def _state(self):
        state = dict(
            schema='guanheng.original-live-intent.v1',  # 固定意图KV协议，不是券商账本。
            identity=self.identity,  # 本状态协议、模型版本及业务参数SHA；部署代码另由Native绑定核验。
            sequence=self.sequence,  # 回调观察序号，不是交易次数或命令UUID。
            buys=sorted(self._buys),  # 已消费原BUY后尚未完成的六位代码集合。
            sells=sorted(self._sells),  # 已消费原SELL的退出意图，实际可卖继续由ASA/WT拥有。
            plan=self._plan,  # 完整策略目标份数，100份倍数；None表示未规划或已完成，不表示清仓。
            last_date=self._last_date,  # 最近至少一个证券消费的闭合决策日ISO；初始为None。
            last_source=self._last_source,  # 当前未完成动作的完整纯结果SHA；没有动作时为None。
            consumed_sha=self._consumed_sha,  # 最近消费结果的摘要，仅供观察修订，不替代逐证券水位。
            consumed_codes=dict(self._consumed_codes),  # 每证券{date,sha256}；缺项表示该证券尚未消费。
            consumed_routes=dict(self._consumed_routes),  # 随意图保存的逐证券消费证据；旧状态可能缺失。
            intent_known_at=self._intent_known_at,  # 原信号实际已知截止，带时区ISO；初始None。
            intent_prices=dict(self._intent_prices))  # 原决策日原价收盘，CNY/份；缺证券为未知，不放宽cap。

        if self.confirmation:
            state['atr_protection'] = self._atr_state  # 按证券保存实际开仓周期及已处理闭合日的原价高点、保护线。
        return state

    def _view(self,context,deadline):
        reason=self.allocation.observe_context(context,deadline=deadline,max_age_seconds=self.max_age)
        if reason is None:
            self.allocation.refresh_internal(lambda symbols: common_prices(
                context,self.mapping,self.ticks,self.participants,now=datetime.now(timezone.utc),
                max_age=self.parameters['quote_max_age_seconds'],symbols=symbols), deadline=deadline)
        broker=context.broker_observation();now=datetime.now(timezone.utc)
        if reason is None:
            if not broker.positions_known or broker.position_received_ms is None:
                reason='broker_position_unknown'
            else:
                stamp=datetime.fromtimestamp(broker.position_received_ms/1000,timezone.utc)
                if not stamp<=now<stamp+timedelta(seconds=self.max_age):reason='broker_position_stale'
        own=self.allocation.strategy_state(self.id,deadline=deadline);_need(own.strategy.strategy_id==self.id,'original_allocation_scope')
        _need(all(row.symbol in self.targets for row in own.strategy.positions),'original_allocation_scope')
        return own,broker,reason

    def _initialize(self,context):
        register_main_minute(context, self.main, deadline=self.start_deadline)
        deadline=min(self.start_deadline,time.monotonic()+self.seconds)
        own,broker,reason=self._view(context,deadline)
        # 原持久状态独立恢复；账户等待留给原调度，INIT不恢复目标或提交委托。
        raw = self.recovery_state.restore(deadline=deadline)
        saved = INTENT_STATE.read(context) if raw is None else self.recovery_state.current
        if self.state_mode=='new':
            _need(saved.value is None and context.facts().fund_pnl==0,'original_new_context_required')
            for symbol in self.targets:
                p=context.position(symbol);_need(p.raw_position==0 and p.raw_valid==0 and p.first_entry==p.last_entry==0,'original_new_context_required')
            view=own.strategy
            _need(view.ledger_cash_cny==self.initial_capital_cny and not view.pending_groups and all(r.quantity==0 for r in view.positions),'original_new_allocation_required')
        else:
            state=json.loads(json.dumps(saved.value))  # 恢复验证不原地改变ASA当前版本。
            if type(state) is dict:
                state.setdefault('consumed_routes', {})  # 旧意图仅保存消费摘要，原信号细节继续未知。
            _need(type(state)is dict and set(state)==set(self._state()) and state['schema']=='guanheng.original-live-intent.v1'
                and state['identity']==self.identity,'original_state_identity')
            _need(type(state['sequence'])is int and state['sequence']>=0,'original_state_sequence')
            for name in ('buys','sells'):_need(type(state[name])is list and len(state[name])==len(set(state[name])) and set(state[name])<=set(self.codes),'original_state_intent')
            if state['plan']is not None:_need(set(state['plan'])==set(self.codes) and all(type(x)is int and x>=0 and x%100==0 for x in state['plan'].values()),'original_state_plan')
            if state['last_date']is not None:_need(date.fromisoformat(state['last_date']).isoformat()==state['last_date'],'original_state_date')
            _need(not set(state['buys'])&set(state['sells']),'original_state_intent')
            if state['last_source'] is not None:_sha(state['last_source'])
            if state['consumed_sha'] is not None:_sha(state['consumed_sha'])
            _need(type(state['consumed_codes'])is dict and set(state['consumed_codes'])<=set(self.codes),'original_state_consumed')
            for row in state['consumed_codes'].values():
                _need(type(row)is dict and set(row)=={'date','sha256'} and date.fromisoformat(row['date']).isoformat()==row['date'],'original_state_consumed');_sha(row['sha256'])
            routes = state['consumed_routes']
            _need(type(routes) is dict and routes.keys() <= state['consumed_codes'].keys(), 'original_state_consumed')
            for code, row in routes.items():
                consumed = state['consumed_codes'][code]
                _need(type(row) is dict and set(row) == {'date', 'sha256', 'decision_at', 'eligible_date',
                                                       'actions', 'model_held', 'auxiliary_missing'}
                      and row['date'] == consumed['date'] and row['sha256'] == consumed['sha256']
                      and date.fromisoformat(row['eligible_date']).isoformat() == row['eligible_date']
                      and row['eligible_date'] > row['date']
                      and datetime.fromisoformat(row['decision_at']).utcoffset() is not None
                      and type(row['actions']) is list and all(a in ('BUY', 'SELL') for a in row['actions'])
                      and (row['model_held'] is None or type(row['model_held']) is bool)
                      and type(row['auxiliary_missing']) is list
                      and all(type(r) is str and re.fullmatch('[a-z_]+', r) for r in row['auxiliary_missing']),
                      'original_state_consumed')
            self._consumed_routes = routes
            if state['intent_known_at'] is not None:
                stamp=datetime.fromisoformat(state['intent_known_at']);_need(stamp.tzinfo is not None,'original_state_time')
            _need(type(state['intent_prices'])is dict and set(state['intent_prices'])<=set(self.codes),'original_state_prices')
            for price in state['intent_prices'].values():
                value=Decimal(str(price));_need(value.is_finite() and value>0,'original_state_prices')
            if state['buys'] or state['sells'] or state['plan'] is not None:
                _need(state['last_source'] is not None and state['intent_known_at'] is not None,'original_state_source')
            self.sequence=state['sequence'];self._buys=set(state['buys']);self._sells=set(state['sells']);self._plan=state['plan'];self._last_date=state['last_date'];self._last_source=state['last_source']
            self._intent_known_at=state['intent_known_at'];self._intent_prices=dict(state['intent_prices']);self._consumed_sha=state['consumed_sha'];self._consumed_codes=dict(state['consumed_codes'])
            if self.confirmation:
                atr = state['atr_protection']
                _need(type(atr) is dict and set(atr) <= set(self.codes), 'confirmation_atr_state')
                for row in atr.values():
                    _need(type(row) is dict and set(row) == {'cycle', 'date', 'peak', 'line'}
                          and type(row['cycle']) is str and bool(row['cycle'])
                          and date.fromisoformat(row['date']).isoformat() == row['date']
                          and ((row['line'] is None and row['peak'] is None)
                               or (all(type(row[key]) in (int, float) and math.isfinite(row[key]) for key in ('peak','line'))
                                   and 0 <= row['line'] <= row['peak'])), 'confirmation_atr_state')
                self._atr_state = atr
        staged = (self.recovery_state.current, None) if raw is not None else self.recovery_state.stage(self._state())
        self.recovery_state.accept(context, staged, deadline=deadline)
        self.initialized=True
        self.publish(self.id,dict(
            status='initialized' if reason is None else 'waiting',  # 状态恢复与当前交易资格分别表达。
            reason=reason,  # 当前账户固定等待原因；None表示本轮已核同。
            signal_consumed_date=self._last_date,  # 已恢复的闭合信号日；没有消费时为None。
            consumed_routes=self._published_consumed_routes(),  # 按执行证券呈现的已提交信号。
            definition=self._definition(),  # 原ctx已核证券声明；ASA暂缺时也保留证券范围。
            strategy_id=self.id,  # 独立原版线上策略身份。
            strategy_version=self.version,  # 本次线上执行模型版本，不改a1/a2历史报告。
            initial_capital_cny=format(self.initial_capital_cny,'f'),  # 本实例明确的初始CNY金额。
            capital_source='ASA:explicit-new-allocation',  # 独立分配由唯一ASA拥有。
            owned_valuation=self._valuation(context,own if reason is None else None,deadline),  # 未核账户不授当前估值资格。
            allocation_observation=allocation_projection(own,include_read_projection=True),  # 自有份额/现金/周期及原账户来源，CNY十进制文本。
            model='signals-from-activation',  # 历史held仅展示，首次从最新合格闭合信号激活。
            execution_qualified=False),  # 本投影不授金融综合资格，执行owner另核真实权限。
            deadline=time.monotonic()+self.seconds)

    def _valuation(self,context,own,deadline):
        """附加观察局限于已有Native借用；预算仅取原profile声明。"""
        from .owned_valuation import owned_valuation
        return owned_valuation(context,own,self.ticks,baseline_cny=self.parameters['initial_capital_cny'],
            baseline_source='original-profile.initial_capital_cny',max_age=self.parameters['quote_max_age_seconds'],
            deadline=deadline)

    def _definition(self):
        """只读已核ctx证券池，不从账户持仓或信号推断交易所。"""
        return dict(
            strategy_id=self.id,  # 本次真实ctx策略身份。
            strategy_version=self.version,  # 已选择线上模型版本。
            symbols=[code+{'SSE':'.SH','SZSE':'.SZ'}[exchange]
                     for exchange,_,code in (symbol.split('.') for symbol in self.mapping.values())])  # 已核执行证券，含零持仓。

    def _published_consumed_routes(self):
        # 执行证券可不同于分析证券，使用本策略已核对的映射关联实际持仓。
        return {self.mapping[code].rsplit('.', 1)[1]: row for code, row in self._consumed_routes.items()}

    def _confirmation_atr(self, prepared, small, own, actual, eligible, sells, new_buys):
        """用实际归属周期推进只升保护线，计算不持有券商或执行器。"""
        from zoneinfo import ZoneInfo
        from .kc50_atr_protection import protection_line

        view = small['confirmation']
        day = small['decision_date']
        updated = {code: row for code, row in self._atr_state.items() if actual[code]}
        rows, exits = {}, []
        recovery = None
        for code, inputs in view['atr_inputs'].items():
            prior = updated.get(code)
            cycle = own.opening_cycles.get(self.mapping[code])
            if prior is not None and cycle is not None and cycle.cycle_id and prior['cycle'] != cycle.cycle_id:
                updated.pop(code)
                prior = None
            row = dict(inputs, quantity=actual[code], line=prior['line'] if prior else None,
                       peak=prior['peak'] if prior else None, status='flat')
            rows[code] = row
            if not actual[code]:
                continue
            if not inputs['qualified']:
                row['status'] = 'atr_history_units_unqualified'
                continue
            if cycle is None or not cycle.cycle_id or not cycle.opened_at:
                row['status'] = 'opening_cycle_unavailable'
                continue
            opened = datetime.fromisoformat(cycle.opened_at).astimezone(ZoneInfo('Asia/Shanghai')).date().isoformat()
            if code in sells:
                row['status'] = 'exit_pending'
                continue
            if not eligible or opened > day:
                row['status'] = 'decision_not_eligible'
                continue
            if code in new_buys:
                updated[code] = dict(cycle=cycle.cycle_id, date=day, peak=None, line=None)
                row.update(peak=None, line=None, status='buy_resets_protection')
                continue
            if prior is not None and prior['date'] >= day:
                row['status'] = 'observed'
                continue
            peak, line = row['peak'], row['line']
            crossed = None
            if (prior is None and opened < day) or (prior and prior['date'] != view['previous_date']):
                if recovery is None:
                    recovery = json.loads(prepared.confirmation_recovery_json or b'{}')
                history = recovery.get(code, {})
                start = opened if prior is None else prior['date']
                if start not in history or view['previous_date'] not in history:
                    row['status'] = 'atr_history_resume_required'
                    continue
                for observed in sorted(history):
                    if observed < start or (prior and observed == start) or observed >= day:
                        continue
                    close, atr = history[observed]
                    peak, line = protection_line(close, atr, inputs['multiplier'], peak, line)
                    if close <= line and crossed is None:
                        crossed = observed
            peak, line = protection_line(inputs['close'], inputs['atr'], inputs['multiplier'], peak, line)
            updated[code] = dict(cycle=cycle.cycle_id, date=day, peak=peak, line=line)
            exit_now = crossed is not None or inputs['close'] <= line
            row.update(peak=peak, line=line, status='exit' if exit_now else 'protected', breach_date=crossed or (day if exit_now else None))
            if exit_now:
                exits.append(code)
        return updated, rows, exits

    def callback(self,context):
        if context.event.kind==1:self._initialize(context);return
        if context.event.kind!=4:return
        _need(self.initialized,'original_not_initialized');deadline=time.monotonic()+self.seconds;self.sequence+=1
        own,broker,account_reason=self._view(context,deadline)
        observation = dict(definition=self._definition(), sequence=self.sequence,
            owned_valuation=self._valuation(context, own if account_reason is None else None, deadline),
            allocation_observation=None if own is None else allocation_projection(own,include_read_projection=True),
            account_observation=asdict(broker), execution_qualified=False,
            signal_consumed_date=self._last_date,  # 已提交的闭合信号日；候选计算不能推进。
            consumed_routes=self._published_consumed_routes())  # 按执行证券呈现的已提交信号。
        if self.execution_enabled and account_reason is None and not self._announced:
            try:
                self._announced = self.recovery_state.restore_target(context, deadline=deadline)
            except TargetQuoteUnavailable:
                self.publish(self.id, dict(observation, status='waiting', reason='target_quote_unavailable'), deadline=deadline)
                return
            if not self._announced and self._plan is None and not self._sells and not self._buys:
                from .profile_facts import announce_shared_hold
                try:
                    announce_shared_hold(context,self.id,self.targets,own,self.allocation,source_identity=self.identity,deadline=deadline)
                except TargetQuoteUnavailable:
                    self.publish(self.id, dict(observation, status='waiting', reason='target_quote_unavailable'), deadline=deadline)
                    return
                self._announced=True
            elif not self._announced:
                # 恢复的未完成目标沿原source/cap，不能以保持动作放宽买入上界。
                quantities={r.symbol:r.quantity for r in own.strategy.positions}
                desired={s:(quantities.get(s,0) if context.position(s).enum_target is None else int(context.position(s).enum_target)) for s in self.targets}
                if self._plan is not None:desired={self.mapping[c]:q for c,q in self._plan.items()}
                for c in self._sells:desired[self.mapping[c]]=0
                caps={}
                if self.parameters['price_policy']=='signal-close-cap':
                    for s,q in desired.items():
                        if q>quantities.get(s,0):
                            raw=self._intent_prices.get(s.rsplit('.',1)[1]);_need(raw is not None,'original_state_cap_missing');ratio=canonical_raw_price(raw,self.ticks[s]);caps[s]=Decimal(ratio.numerator)/Decimal(ratio.denominator)
                self.allocation.prepare_intent(self.id,context.event.epoch,source_sha256=self._last_source,known_at=self._intent_known_at,buy_price_caps=caps,common_prices=(),deadline=deadline)
                try:
                    _need(dict(context.set_targets(tuple(desired.items())))==desired,'original_target_readback')
                except TargetQuoteUnavailable:
                    self.publish(self.id, dict(observation, status='waiting', reason='target_quote_unavailable'), deadline=deadline)
                    return
                self._announced=True
        read=self.signals.latest();small=None if read.value is None else read.value.projection()
        candidate=dict(observation,
            strategy_id=self.id,  # 当前独立策略身份。
            strategy_version=self.version,  # 线上模型版本，不冒充冻结回测版本。
            price_policy=self.parameters['price_policy'],  # 显式执行价格模型；不是已成交价格保证。
            timing_policy=self.parameters['timing_policy'],  # 下一会话首个具备条件的分钟调度。
            signal=small,  # 后台不可变小投影；无最后成功值时为None。
            signal_ready=read.ready,  # 本轮发布/计算是否成功，逐路由资格另列。
            signal_reason=read.reason,  # 固定等待/失败分类，缺省None。
            )
        candidate['signal_revision_after_consumption']=small is not None and self._last_date==small['decision_date'] and self._consumed_sha!=small['signal_sha256']
        def waiting(reason):
            self.publish(self.id,dict(candidate,status='waiting',reason=reason),deadline=deadline)
        if account_reason is not None:waiting(account_reason);return
        if not read.ready or small is None:waiting('prepared_signal_unavailable');return
        # 指数等上下文参考价留在原信号；恢复cap只持有本策略交易范围，保持写入/读回合同一致。
        intent_source_prices = {code: price for code, price in small['signal_close_prices'].items() if code in self.codes}
        qualifications=small.get('route_qualification',{})
        _need(type(qualifications)is dict and set(qualifications)==set(self.codes),'original_route_qualification')
        candidate['route_qualification']=qualifications
        trade=datetime.strptime(str(context.event.tdate),'%Y%m%d').date().isoformat()
        actual={c:0 for c in self.codes}
        for p in own.strategy.positions:actual[self.analysis_codes[p.symbol]]=p.quantity
        buys=set(self._buys);sells={c for c in self._sells if actual[c]>0};plan=None if self._plan is None else dict(self._plan)
        last_date,last_source=self._last_date,self._last_source
        consumed_sha=self._consumed_sha;consumed_codes=dict(self._consumed_codes)
        consumed_routes = dict(self._consumed_routes)
        intent_known_at,intent_prices=self._intent_known_at,dict(self._intent_prices)
        eligible=small['eligible_date']==trade and small['decision_date']<trade
        consumed_any=False
        confirmation = small['confirmation'] if self.confirmation else None
        blocked_buys = []
        new_buys = set()
        atr_state = None
        if eligible:
            for c,rows in small['signals_today'].items():
                _need(c in self.codes,'original_signal_scope')
                prior=consumed_codes.get(c)
                if not qualifications[c]['qualified'] or (prior is not None and prior['date']>=small['decision_date']):continue
                if confirmation is not None and any(row['action']=='BUY' for row in rows) and not confirmation['atr_inputs'][c]['qualified']:
                    blocked_buys.append(c)
                    continue
                consumed_codes[c]=dict(
                    date=small['decision_date'],  # 此证券实际消费的闭合决策日ISO。
                    sha256=small['signal_sha256'])  # 当时完整纯结果SHA；后继修订不重复消费。
                missing = set()
                for entry in qualifications[c].get('optional_diagnostics', ()):
                    reason, _, suffix = entry.partition(':')
                    if suffix in ('', c):
                        missing.add(reason)
                consumed_routes[c] = dict(
                    **consumed_codes[c],
                    decision_at=small['decision_at'],  # 当时的信号知晓截止，带时区ISO。
                    eligible_date=small['eligible_date'],  # 允许使用此信号的交易日。
                    actions=[row['action'] for row in rows],  # 本日实际消费的原BUY/SELL；空为未触发。
                    model_held=small['model_state'][c]['held'],  # 历史模型持仓，与实际份额独立。
                    auxiliary_missing=sorted(missing))  # 此证券及全局辅助缺项原因码。
                consumed_any=True
                for row in rows:
                    _need(row['date']==small['decision_date'] and row['action'] in ('BUY','SELL'),'original_signal_record')
                    if row['action']=='BUY':
                        buys.add(c);sells.discard(c);plan=None
                        new_buys.add(c)
                    else:sells.add(c);buys.discard(c);plan=None if plan is None else dict(plan,**{c:0})
                    last_source=small['signal_sha256'];intent_known_at=small['decision_at'];intent_prices=dict(intent_source_prices)
            if consumed_any:last_date=small['decision_date'];consumed_sha=small['signal_sha256']
        if confirmation is not None:
            atr_state, protection, exits = self._confirmation_atr(read.value,small,own,actual,eligible,sells,new_buys)
            candidate['atr_protection'] = protection
            candidate['atr_blocked_buy_codes'] = blocked_buys
            candidate['atr_exit_codes'] = exits
            for code in exits:
                sells.add(code);buys.discard(code);plan=None if plan is None else dict(plan,**{code:0})
            # 未成交增仓仍按首次信号的价格上界和来源；新的ATR退出只缩减目标。
            if exits and not buys and (plan is None or all(quantity <= actual[code] for code, quantity in plan.items())):
                last_source=small['signal_sha256'];intent_known_at=small['decision_at'];intent_prices=dict(intent_source_prices)
        if not consumed_any and not (buys or sells or plan is not None) and atr_state == (self._atr_state if self.confirmation else None):
            if blocked_buys:waiting('atr_history_units_unqualified')
            elif eligible and any(not r['qualified'] for r in qualifications.values()):waiting('route_data_unqualified')
            elif not eligible:waiting('signal_session_not_eligible')
            else:self.publish(self.id, dict(candidate, status='holding', reason=None,
                signal_consumed_date=last_date), deadline=deadline)
            return
        now=datetime.now(timezone.utc);prices={}
        for c in self.codes:
            value=quote_value(context,self.mapping[c],self.ticks[self.mapping[c]],now=now,max_age=self.parameters['quote_max_age_seconds'])
            if value is not None:prices[c]=value[0]
        if plan is not None and all(actual[c]==q for c,q in plan.items()):plan=None;buys.clear()
        converged_residual=False
        if (plan is not None and not sells
                and not own.strategy.pending_groups
                and own.strategy.reserved_cash_cny==0
                and all(actual[c]<=plan[c] for c in self.codes)):
            remaining_buys=[c for c in self.codes if plan[c]>actual[c]]
            if remaining_buys and all(c in prices for c in remaining_buys):
                spendable=Fraction(own.strategy.spendable_cash_cny)
                if all(spendable<self._buy_lot_cost(c,100,self._planning_buy_price(c,prices[c],intent_prices))
                       for c in remaining_buys):
                    plan=None
                    buys.clear()
                    converged_residual=True
        if buys and plan is None:
            active=({c for c,q in actual.items() if q>0}|buys)-sells
            if active and all(c in prices for c in active) and all(c in prices for c,q in actual.items() if q):
                nav=Fraction(own.strategy.ledger_cash_cny)+sum((q*prices[c] for c,q in actual.items() if q),Fraction(0))
                if nav>0:
                    weights = dict.fromkeys(active,1)
                    if confirmation is not None:
                        from guanheng_strategy_original.kc50_confirmation import allocation
                        weights, candidate['style'] = allocation(confirmation['style_state'],active)
                    total = sum(weights.values())
                    buy_prices={c:self._planning_buy_price(c,prices[c],intent_prices) for c in active}
                    unit_costs={c:self._buy_unit_cost(c,buy_prices[c]) for c in active}
                    initial_sells=sum(self._fee_bound(c,actual[c],prices[c],side='sell') for c in sells if actual[c]>0)
                    budget=max(Fraction(0),nav-initial_sells)
                    plan={c:int(budget*weights[c]/total/(unit_costs[c] if c in buys else prices[c])/100)*100 if c in active else 0 for c in self.codes}
                    sell_fees=sum(self._fee_bound(c,actual[c]-plan[c],prices[c],side='sell') for c in self.codes if plan[c]<actual[c])
                    if sell_fees!=initial_sells:
                        budget=max(Fraction(0),nav-sell_fees)
                        plan={c:int(budget*weights[c]/total/(unit_costs[c] if plan[c]>actual[c] else prices[c])/100)*100 if c in active else 0 for c in self.codes}
                    if confirmation is not None:
                        for code in active:
                            if not confirmation['atr_inputs'][code]['qualified'] or (actual[code] and protection[code]['status'] in ('atr_history_resume_required','opening_cycle_unavailable')):
                                plan[code] = min(plan[code], actual[code])
                    sell_net=sum((actual[c]-plan[c])*prices[c]-self._fee_bound(c,actual[c]-plan[c],prices[c],side='sell')
                                 for c in self.codes if plan[c]<actual[c])
                    available=Fraction(own.strategy.ledger_cash_cny)+sell_net
                    buy_need=sum(self._buy_lot_cost(c,plan[c]-actual[c],buy_prices[c]) for c in active if plan[c]>actual[c])
                    while buy_need>available:
                        buy_codes=[c for c in active if plan[c]>actual[c]]
                        if not buy_codes:break
                        target=max(buy_codes,key=lambda c:((plan[c]-actual[c])*buy_prices[c],plan[c]-actual[c],c))
                        step_cost=self._buy_unit_cost(target,buy_prices[target])*100
                        lots=min((plan[target]-actual[target])//100,
                                 max(1,int((buy_need-available)/step_cost)) if step_cost>0 else 1)
                        plan[target]-=lots*100
                        buy_need=sum(self._buy_lot_cost(c,plan[c]-actual[c],buy_prices[c]) for c in active if plan[c]>actual[c])
        desired=dict(actual) if converged_residual else {c:(actual[c] if context.position(self.mapping[c]).enum_target is None else int(context.position(self.mapping[c]).enum_target)) for c in self.codes} if plan is None else dict(plan)
        for c in sells:desired[c]=0
        vector=tuple((self.mapping[c],desired[c]) for c in self.codes)
        comparison = {code: context.position(symbol).enum_target for code, symbol in self.mapping.items()}
        changed=any((actual[code] if self.confirmation and comparison[code] is None else comparison[code])!=quantity
                    for code,quantity in desired.items())
        caps={}
        if self.parameters['price_policy']=='signal-close-cap':
            for c in self.codes:
                if desired[c]>actual[c]:
                    raw=intent_prices.get(c)
                    if raw is None:waiting('signal_raw_close_missing');return
                    ratio=canonical_raw_price(raw,self.ticks[self.mapping[c]]);caps[self.mapping[c]]=Decimal(ratio.numerator)/Decimal(ratio.denominator)
        commons=common_prices(context,self.mapping,self.ticks,self.participants,now=now,max_age=self.parameters['quote_max_age_seconds'])
        candidate.update(
            status='targets_ready' if changed else 'waiting' if blocked_buys else 'holding',  # 目标是否需改变，不表示券商已成交。
            reason='atr_history_units_unqualified' if blocked_buys else None,  # 保留被拦截的买入原因。
            desired_targets=dict(vector),  # 标准代码到完整目标份数；100份倍数，非资金权重。
            buy_intents=sorted(buys),  # 自有组合尚待完成的原BUY代码。
            sell_intents=sorted(sells),  # 自有组合尚待退出的原SELL代码。
            signal_consumed_date=last_date,  # 最近消费闭合日，允许部分证券尚未合格。
            signal_revision_after_consumption=self._last_date==small['decision_date'] and self._consumed_sha!=small['signal_sha256'])  # 同日更晚修订只展示差异。
        self.publish(self.id,candidate,preview=True,deadline=deadline)
        state=dict(
            schema='guanheng.original-live-intent.v1',  # 同_state声明的唯一意图协议。
            identity=self.identity,  # 当前配置/代码身份SHA。
            sequence=self.sequence,  # 本次已完成回调观察序号。
            buys=sorted(buys),  # 尚未完成的BUY六位代码。
            sells=sorted(sells),  # 尚未完成的SELL六位代码。
            plan=plan,  # 完整策略目标份数或尚未规划/已完成的None。
            last_date=last_date,  # 最近实际消费的闭合决策日。
            last_source=last_source,  # 本轮未完成动作原纯结果SHA。
            consumed_sha=consumed_sha,  # 最近消费摘要，独立于当前意图来源。
            consumed_codes=consumed_codes,  # 逐证券决策日/原SHA，缺项尚未消费。
            consumed_routes=consumed_routes,  # 逐证券当时消费的明细，与原意图同次提交。
            intent_known_at=intent_known_at,  # 原信号已知时刻，带时区ISO或初始None。
            intent_prices=intent_prices)  # 原价收盘CNY/份，不借新日结果重写旧cap。
        if self.confirmation:
            state['atr_protection'] = atr_state
        staged = self.recovery_state.stage(state)
        submitting = changed and (sells or plan is not None or converged_residual) and self.execution_enabled
        if submitting:
            _need(all(type(q)is int and q>=0 and q%100==0 for _,q in vector),'original_target_quantity')
            self.allocation.prepare_intent(self.id,context.event.epoch,source_sha256=last_source,known_at=intent_known_at,
                buy_price_caps=caps,common_prices=commons,strategy_state=self.recovery_state.for_target(staged),deadline=deadline)
            try:
                _need(dict(context.set_targets(vector))==dict(vector),'original_target_readback')
            except TargetQuoteUnavailable:
                candidate.pop('desired_targets', None)
                candidate['signal_consumed_date'] = self._last_date
                waiting('target_quote_unavailable')
                return
        self.recovery_state.accept(context, staged, target_committed=submitting, deadline=deadline)
        if self.confirmation:
            self._atr_state = atr_state
        self._buys,self._sells,self._plan,self._last_date,self._last_source=buys,sells,plan,last_date,last_source
        self._intent_known_at,self._intent_prices,self._consumed_sha=intent_known_at,intent_prices,consumed_sha
        self._consumed_codes=consumed_codes
        self._consumed_routes = consumed_routes
        self.publish(self.id,dict(candidate, consumed_routes=self._published_consumed_routes()),deadline=deadline)
