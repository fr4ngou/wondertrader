from wtpy import BaseCtaStrategy, CtaContext
import numpy as np


class StraDualThrust(BaseCtaStrategy):
    def __init__(
        self,
        name: str,
        code: str,
        barCnt: int = 50,
        period: str = 'm5',
        days: int = 30,
        k1: float = 0.1,
        k2: float = 0.1,
        isForStk: bool = False,
        lot: int = 100,
    ):
        BaseCtaStrategy.__init__(self, name)
        self.__days__ = days
        self.__k1__ = k1
        self.__k2__ = k2
        self.__period__ = period
        self.__bar_cnt__ = barCnt
        self.__code__ = code
        self.__is_stk__ = isForStk
        self.__lot__ = lot

    def on_init(self, context: CtaContext):
        code = self.__code__
        context.stra_prepare_bars(code, self.__period__, self.__bar_cnt__, isMain=True)
        context.stra_sub_ticks(code)
        context.stra_log_text('DualThrust inited')
        self.xxx = context.user_load_data('xxx', 1)

    def on_tick(self, context: CtaContext, stdCode: str, newTick: dict):
        return

    def on_calculate(self, context: CtaContext):
        code = self.__code__
        trdUnit = 1
        if self.__is_stk__:
            get_comm = getattr(context, 'stra_get_comminfo', None)
            comminfo = get_comm(code) if callable(get_comm) else None
            minlots = getattr(comminfo, 'minlots', None) if comminfo is not None else None
            trdUnit = int(minlots) if isinstance(minlots, (int, float)) and int(minlots) > 0 else self.__lot__

        np_bars = context.stra_get_bars(code, self.__period__, self.__bar_cnt__, isMain=True)
        days = self.__days__
        if np_bars is None or len(np_bars.closes) < days:
            return

        k1 = self.__k1__
        k2 = self.__k2__
        closes = np_bars.closes
        highs = np_bars.highs
        lows = np_bars.lows

        hh = np.amax(highs[-days:-1])
        hc = np.amax(closes[-days:-1])
        ll = np.amin(lows[-days:-1])
        lc = np.amin(closes[-days:-1])

        openpx = np_bars.opens[-1]
        highpx = np_bars.highs[-1]
        lowpx = np_bars.lows[-1]

        span = max(hh - lc, hc - ll)
        upper_bound = openpx + k1 * span
        lower_bound = openpx - k2 * span

        curPos = context.stra_get_position(code) / trdUnit
        if curPos == 0:
            if highpx >= upper_bound:
                context.stra_enter_long(code, 1 * trdUnit, 'enterlong')
                self.xxx = 1
                context.user_save_data('xxx', self.xxx)
                return
            if lowpx <= lower_bound and not self.__is_stk__:
                context.stra_enter_short(code, 1 * trdUnit, 'entershort')
                return
        elif curPos > 0:
            if lowpx <= lower_bound:
                context.stra_exit_long(code, 1 * trdUnit, 'exitlong')
                return
        else:
            if highpx >= upper_bound and not self.__is_stk__:
                context.stra_exit_short(code, 1 * trdUnit, 'exitshort')
                return
