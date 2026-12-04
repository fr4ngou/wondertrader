"""标准 CTA 回调的回测错误传播，适用于独立的 wtpy 策略。"""
from wtpy import BaseCtaStrategy


class CheckedStrategy(BaseCtaStrategy):
    """ctypes 的回调异常不会自动传回 Python 主程序，保存首错并停止策略动作。"""

    def __init__(self, name):
        super().__init__(name)
        self.failure = None
        self.ended = False

    def dispatch(self, method, context, *args):
        if self.failure is None:
            try:
                if not context.is_backtest:
                    raise RuntimeError("此策略只接受回测上下文")
                method(context, *args)
            except Exception as exc:
                self.failure = exc

    def on_init(self, context):
        self.dispatch(self.initialize, context)

    def on_calculate(self, context):
        self.dispatch(self.calculate, context)

    def on_backtest_end(self, context):
        self.ended = True

    def check_end(self):
        if self.failure is not None:
            raise RuntimeError("wtpy 策略回调失败") from self.failure
        if not self.ended:
            raise RuntimeError("没有收到原生回测结束回调")
