from datetime import datetime

from wtpy import BaseHftStrategy, HftContext


def makeTime(date: int, time: int, secs: int):
    return datetime(
        year=int(date / 10000),
        month=int(date % 10000 / 100),
        day=date % 100,
        hour=int(time / 100),
        minute=time % 100,
        second=int(secs / 1000),
        microsecond=secs % 1000 * 1000,
    )


class HftStraDemo(BaseHftStrategy):
    def __init__(
        self,
        name: str,
        code: str,
        expsecs: int = 5,
        offset: int = 0,
        freq: int = 10,
        *,
        stock_lot=None,
    ):
        BaseHftStrategy.__init__(self, name)
        self.__code__ = code
        self.__expsecs__ = expsecs
        self.__offset__ = offset
        self.__stock_lot__ = stock_lot
        self.__freq__ = freq

        self.__last_tick__ = None
        self.__orders__ = dict()
        self.__last_entry_time__ = None
        self.__cancel_cnt__ = 0
        self.__channel_ready__ = False

    def on_init(self, context: HftContext):
        context.stra_sub_ticks(self.__code__)
        self.__ctx__ = context

    def check_orders(self):
        if len(self.__orders__.keys()) > 0 and self.__last_entry_time__ is not None:
            now = makeTime(
                self.__ctx__.stra_get_date(),
                self.__ctx__.stra_get_time(),
                self.__ctx__.stra_get_secs(),
            )
            span = now - self.__last_entry_time__
            if span.total_seconds() > self.__expsecs__:
                for localid in list(self.__orders__):
                    self.__ctx__.stra_cancel(localid)
                    self.__cancel_cnt__ += 1
                    self.__ctx__.stra_log_text('cancelcount -> %d' % (self.__cancel_cnt__))

    def on_tick(self, context: HftContext, stdCode: str, newTick: dict):
        if self.__code__ != stdCode:
            return
        if len(self.__orders__.keys()) != 0:
            self.check_orders()
            return
        if not self.__channel_ready__:
            return

        self.__last_tick__ = newTick
        if self.__last_entry_time__ is not None:
            now = makeTime(
                self.__ctx__.stra_get_date(),
                self.__ctx__.stra_get_time(),
                self.__ctx__.stra_get_secs(),
            )
            span = now - self.__last_entry_time__
            if span.total_seconds() <= self.__freq__:
                return

        signal = 0
        price = newTick['price']
        if newTick['ask_qty_0'] + newTick['bid_qty_0'] <= 0:
            return
        pxInThry = (
            newTick['bid_price_0'] * newTick['ask_qty_0']
            + newTick['ask_price_0'] * newTick['bid_qty_0']
        ) / (newTick['ask_qty_0'] + newTick['bid_qty_0'])

        context.stra_log_text('理论价格%f，最新价：%f' % (pxInThry, price))
        if pxInThry > price:
            signal = 1
            context.stra_log_text('出现正向信号')
        elif pxInThry < price:
            signal = -1
            context.stra_log_text('出现反向信号')

        if self.__stock_lot__ and context.stra_get_undone(self.__code__) != 0:
            return
        if signal != 0:
            curPos = context.stra_get_position(self.__code__)
            commInfo = context.stra_get_comminfo(self.__code__)
            now = makeTime(
                self.__ctx__.stra_get_date(),
                self.__ctx__.stra_get_time(),
                self.__ctx__.stra_get_secs(),
            )
            if signal > 0 and curPos <= 0:
                targetPx = price + commInfo.pricetick * self.__offset__
                ids = context.stra_buy(self.__code__, targetPx, self.__stock_lot__ or 1, 'buy')
                for localid in ids:
                    self.__orders__[localid] = localid
                self.__last_entry_time__ = now
            elif signal < 0 and (curPos >= self.__stock_lot__ if self.__stock_lot__ else curPos >= 0):
                if self.__stock_lot__ and context.stra_get_position(self.__code__, True) < self.__stock_lot__:
                    return
                targetPx = price - commInfo.pricetick * self.__offset__
                ids = context.stra_sell(self.__code__, targetPx, self.__stock_lot__ or 1, 'sell')
                for localid in ids:
                    self.__orders__[localid] = localid
                self.__last_entry_time__ = now

    def on_bar(self, context: HftContext, stdCode: str, period: str, newBar: dict):
        return

    def on_channel_ready(self, context: HftContext):
        undone = context.stra_get_undone(self.__code__)
        if not self.__stock_lot__ and undone != 0 and not self.__orders__:
            context.stra_log_text('%s存在不在管理中的未完成单%f手，全部撤销' % (self.__code__, undone))
            isBuy = undone > 0
            ids = context.stra_cancel_all(self.__code__, isBuy)
            for localid in ids:
                self.__orders__[localid] = localid
            self.__cancel_cnt__ += len(ids)
            context.stra_log_text('cancelcnt -> %d' % (self.__cancel_cnt__))
        self.__channel_ready__ = True

    def on_channel_lost(self, context: HftContext):
        context.stra_log_text('交易通道连接丢失')
        self.__channel_ready__ = False

    def on_entrust(self, context: HftContext, localid: int, stdCode: str, bSucc: bool, msg: str, userTag: str):
        if bSucc:
            context.stra_log_text('%s下单成功，本地单号：%d' % (stdCode, localid))
        else:
            context.stra_log_text('%s下单失败，本地单号：%d，错误信息：%s' % (stdCode, localid, msg))

    def on_order(
        self,
        context: HftContext,
        localid: int,
        stdCode: str,
        isBuy: bool,
        totalQty: float,
        leftQty: float,
        price: float,
        isCanceled: bool,
        userTag: str,
    ):
        if localid not in self.__orders__:
            return
        if isCanceled or leftQty == 0:
            self.__orders__.pop(localid)
            if self.__cancel_cnt__ > 0:
                self.__cancel_cnt__ -= 1
                self.__ctx__.stra_log_text('cancelcount -> %d' % (self.__cancel_cnt__))
        return

    def on_trade(
        self,
        context: HftContext,
        localid: int,
        stdCode: str,
        isBuy: bool,
        qty: float,
        price: float,
        userTag: str,
    ):
        return
