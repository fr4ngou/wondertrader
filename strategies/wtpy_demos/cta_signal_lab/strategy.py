"""单标的均线与区间突破纯净 wtpy CTA 示例（在线只读观察由宿主透明接管）。"""
import json
from pathlib import Path
from statistics import fmean

from wtpy import BaseCtaStrategy


class SignalObserver(BaseCtaStrategy):
    def __init__(
        self,
        name: str,
        code: str,
        rule: str = 'ma',
        days: int = 5,
        period: str = 'd1',
        barCnt: int = 12,
        isForStk: bool = True,
        lot: int = 100,
    ):
        super().__init__(name)
        self.code = code
        self.rule = rule
        self.window = days
        self.period = period
        self.bar_count = barCnt
        self.is_for_stk = isForStk
        self.lot = lot

    def on_init(self, context):
        context.stra_prepare_bars(self.code, self.period, self.bar_count, isMain=True)
        context.stra_sub_ticks(self.code)
        context.stra_log_text(f'{self.name()} ready: {self.rule}, {self.code}, window={self.window}')

    def on_calculate(self, context):
        bars = context.stra_get_bars(self.code, self.period, self.bar_count, isMain=True)
        if bars is None or len(bars.closes) <= self.window:
            return
        price = float(bars.closes[-1])
        previous = slice(-self.window - 1, -1)
        if self.rule == 'ma':
            target = price > fmean(bars.closes[previous])
        else:
            target = price > max(bars.highs[previous])
        context.stra_log_text(f'{self.name()} {self.rule}: close={price:.4f}, signal={int(target)}')
        if self.lot:
            context.stra_set_position(self.code, self.lot if target else 0, self.rule)


def create_strategy(settings=None, *, lot=100):
    manifest = json.loads(Path(__file__).with_name('strategy.json').read_bytes())
    values = settings if settings is not None else {
        'instruments': manifest['instruments'],
        'parameters': {key: field['default'] for key, field in manifest['parameters'].items()},
    }
    code, = values['instruments']
    params = values['parameters']
    rule, window = params['rule'], params['days']
    if rule not in ('ma', 'breakout') or type(window) is not int or not 2 <= window < params['barCnt']:
        raise ValueError('规则应为 ma 或 breakout，计算窗口须小于预热根数')
    return SignalObserver(
        name=values.get('instance_name', manifest['id']),
        code=code,
        rule=rule,
        days=window,
        period=params['period'],
        barCnt=params['barCnt'],
        isForStk=params.get('isForStk', True),
        lot=lot,
    )
