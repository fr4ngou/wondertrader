from wtpy import BaseCtaStrategy
from wtpy import CtaContext
import numpy as np

class StraDualThrust(BaseCtaStrategy):
    
    def __init__(self, name:str, code:str, barCnt:int, period:str, days:int, k1:float, k2:float, isForStk:bool = False, lot:int = 100):
        BaseCtaStrategy.__init__(self, name)

        self.heartbeat = self.history = None
        self.observe_only = False
        self.__days__ = days
        self.__k1__ = k1
        self.__k2__ = k2

        self.__period__ = period
        self.__bar_cnt__ = barCnt
        self.__code__ = code

        self.__is_stk__ = isForStk
        self.__lot__ = lot

    def on_init(self, context:CtaContext):
        code = self.__code__    #品种代码

        #这里演示了品种信息获取的接口
        #pInfo = context.stra_get_comminfo(code)
        #print(pInfo)

        context.stra_prepare_bars(code, self.__period__, self.__bar_cnt__, isMain = True)
        context.stra_sub_ticks(code)
        context.stra_log_text("DualThrust inited")

        #读取存储的数据
        self.xxx = context.user_load_data('xxx',1)
        if self.heartbeat:
            self.heartbeat.update(initialization='ready')

    def on_tick(self, context: CtaContext, stdCode: str, newTick: dict):
        if self.heartbeat:
            self.heartbeat.market()
    
    def on_calculate(self, context:CtaContext):
        if self.heartbeat:
            try:
                return self.heartbeat.callback(self._calculate, context)
            except Exception as exc:
                self.heartbeat.decision("skipped")
                print("DualThrust 本轮计算失败", type(exc).__name__, flush=True)
                return
        self._calculate(context)

    def _skip_member(self, context):
        if self.heartbeat:
            self.heartbeat.decision("skipped")
        if getattr(self, "allocation", None):
            self.allocation.signal(self.member_id, context.stra_get_date(), context.stra_get_time(),
                                   None, False, False, self.__lot__)

    def _calculate(self, context:CtaContext):
        code = self.__code__    #品种代码

        trdUnit = 1
        if self.__is_stk__:
            trdUnit = self.__lot__

        #读取最近50条1分钟线(dataframe对象)
        if self.history:
            try:
                np_bars = self.history(context, code, self.__period__, self.__bar_cnt__)
            except Exception as exc:
                self._skip_member(context)
                context.stra_log_text(f'暂停本轮计算，历史数据不完整 {exc if isinstance(exc, ValueError) else type(exc).__name__}')
                return
        else:
            np_bars = context.stra_get_bars(code, self.__period__, self.__bar_cnt__, isMain=True)

        #把策略参数读进来，作为临时变量，方便引用
        days = self.__days__
        k1 = self.__k1__
        k2 = self.__k2__

        #平仓价序列、最高价序列、最低价序列
        if getattr(self, 'replay', None) and np_bars is not None and len(np_bars.closes):
            self.replay.bar(context, code, int(np_bars.bartimes[-1]),
                            [float(series[-1]) for series in (np_bars.opens, np_bars.highs, np_bars.lows, np_bars.closes)])
        if np_bars is None or len(np_bars.closes) < days:
            self._skip_member(context)
            return
        closes = np_bars.closes
        highs = np_bars.highs
        lows = np_bars.lows

        #读取days天之前到上一个交易日位置的数据
        hh = np.amax(highs[-days:-1])
        hc = np.amax(closes[-days:-1])
        ll = np.amin(lows[-days:-1])
        lc = np.amin(closes[-days:-1])

        #读取今天的开盘价、最高价和最低价
        # lastBar = df_bars.get_last_bar()
        openpx = np_bars.opens[-1]
        highpx = np_bars.highs[-1]
        lowpx = np_bars.lows[-1]

        '''
        !!!!!这里是重点
        1、首先根据最后一条K线的时间，计算当前的日期
        2、根据当前的日期，对日线进行切片,并截取所需条数
        3、最后在最终切片内计算所需数据
        '''

        #确定上轨和下轨
        upper_bound = openpx + k1* max(hh-lc,hc-ll)
        lower_bound = openpx - k2* max(hh-lc,hc-ll)

        if self.heartbeat:
            self.heartbeat.decision()
        if self.observe_only:
            return
        if getattr(self, "allocation", None):
            self.allocation.signal(self.member_id, context.stra_get_date(), context.stra_get_time(),
                                   context.stra_get_price(code), highpx >= upper_bound, lowpx <= lower_bound, trdUnit,
                                   label=int(np_bars.bartimes[-1]))
            return
        if self.heartbeat and not self.heartbeat.allow_write():
            return
        #读取当前仓位
        curPos = context.stra_get_position(code)/trdUnit

        if curPos == 0:
            if highpx >= upper_bound:
                context.stra_enter_long(code, 1*trdUnit, 'enterlong')
                # context.stra_log_text(f"向上突破{highpx:.2f}>={upper_bound:.2f}，多仓进场")
                #修改并保存
                self.xxx = 1
                context.user_save_data('xxx', self.xxx)
                return

            if lowpx <= lower_bound and not self.__is_stk__:
                context.stra_enter_short(code, 1*trdUnit, 'entershort')
                # context.stra_log_text(f"向下突破{lowpx:.2f}<={lower_bound:.2f}，空仓进场")
                return
        elif curPos > 0:
            if lowpx <= lower_bound:
                context.stra_exit_long(code, 1*trdUnit, 'exitlong')
                # context.stra_log_text(f"向下突破{lowpx:.2f}<={lower_bound:.2f}，多仓出场")
                #raise Exception("except on purpose")
                return
        else:
            if highpx >= upper_bound and not self.__is_stk__:
                context.stra_exit_short(code, 1*trdUnit, 'exitshort')
                # context.stra_log_text(f"向上突破{highpx:.2f}>={upper_bound:.2f}，空仓出场")
                return