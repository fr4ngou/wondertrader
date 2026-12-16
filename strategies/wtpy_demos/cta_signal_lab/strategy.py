"""两个单标的 CTA 示例共用同一入口，在线只记录信号。"""
import json
from pathlib import Path
from statistics import fmean

from wtpy import BaseCtaStrategy


class SignalObserver(BaseCtaStrategy):
    def __init__(self, name, code, rule, window, period, bar_count, replay_lot):
        super().__init__(name)
        self.code, self.rule, self.window = code, rule, window
        self.period, self.bar_count = period, bar_count
        self.replay_lot = replay_lot
        self.heartbeat = self.history = self.replay = None

    def on_init(self, context):
        context.stra_prepare_bars(self.code, self.period, self.bar_count, isMain=True)
        context.stra_sub_ticks(self.code)
        context.stra_log_text(f'{self.name()} ready: {self.rule}, {self.code}, window={self.window}')
        if self.heartbeat:
            self.heartbeat.update(initialization='ready')
            self.on_calculate(context)

    def on_tick(self, context, code, tick):
        if self.heartbeat:
            self.heartbeat.market()

    def on_calculate(self, context):
        if self.heartbeat:
            self.heartbeat.callback(self._calculate, context)
        else:
            self._calculate(context)

    def _calculate(self, context):
        if self.history:
            try:
                bars = self.history(context, self.code, self.period, self.bar_count)
            except Exception as error:
                self.heartbeat.decision('skipped')
                context.stra_log_text(f'{self.name()} history unavailable: {error if isinstance(error, ValueError) else type(error).__name__}')
                return
        else:
            bars = context.stra_get_bars(self.code, self.period, self.bar_count, isMain=True)
        if bars is None or len(bars.closes) <= self.window:
            if self.heartbeat:
                self.heartbeat.decision('skipped')
            return
        if self.replay:
            self.replay.bar(context, self.code, int(bars.bartimes[-1]),
                            [float(series[-1]) for series in (bars.opens, bars.highs, bars.lows, bars.closes)])
        price = float(bars.closes[-1])
        previous = slice(-self.window - 1, -1)
        if self.rule == 'ma':
            target = price > fmean(bars.closes[previous])
        else:
            target = price > max(bars.highs[previous])
        context.stra_log_text(f'{self.name()} {self.rule}: close={price:.4f}, signal={int(target)}')
        if self.heartbeat:
            self.heartbeat.decision()
        if self.replay and self.replay_lot:
            context.stra_set_position(self.code, self.replay_lot if target else 0, self.rule)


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
    return SignalObserver(values.get('instance_name', manifest['id']), code, rule, window,
                          params['period'], params['barCnt'], lot)
