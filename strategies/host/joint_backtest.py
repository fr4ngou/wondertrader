"""单个 WT CTA 时钟驱动多个隔离策略；订单与账本只存在于本次离线任务。"""
import argparse
from contextlib import chdir
import csv
from datetime import date
from hashlib import sha256
import json
from pathlib import Path

from wtpy import BaseCtaStrategy, EngineType, WtBtEngine

from ..backtest_paths import JOINT_CTA_STRATEGY, PORTFOLIO_FILE, backtest_run, check_backtest
from ..market_data import configure_backtest
from .joint_execution import Portfolio
from .manifest import StrategyManifest, discover_strategies, instantiate_user_strategy


class MemberBacktestContext:
    """只转发行情读取；成员私有数据、目标和持仓按实例隔离。"""

    def __init__(self, clock, member):
        self.clock = clock
        self.name = member.get('instance_name') or member['strategy']
        self.codes = member['instruments']
        self.data = {}

    def stra_get_bars(self, code, period, count, isMain=False):
        if code not in self.codes or period != self.clock.period:
            raise ValueError('成员须读取快照中的标的和主周期')
        return self.clock.context.stra_get_bars(code, period, count, isMain=code == self.clock.main)

    stra_prepare_bars = stra_get_bars

    def stra_sub_ticks(self, code):
        self.clock.context.stra_sub_ticks(code)

    def stra_log_text(self, text):
        self.clock.context.stra_log_text(f'{self.name}: {text}')

    def user_load_data(self, key, default=None):
        return self.data.get(key, default)

    def user_save_data(self, key, value):
        self.data[key] = value

    def stra_get_date(self):
        return self.clock.stamp // 10000

    def stra_get_time(self):
        return self.clock.stamp % 10000

    def stra_get_position(self, code):
        return self.clock.portfolio.position(self.name, code, self.stra_get_date())

    def stra_set_position(self, code, qty, usertag=''):
        if code not in self.codes or not self.clock.stamp:
            raise ValueError('仅可在闭合 K 线上设置成员标的目标')
        self.clock.targets[self.name, code] = qty

    def stra_enter_long(self, code, qty, usertag=''):
        self.stra_set_position(code, self.stra_get_position(code) + qty, usertag)

    def stra_exit_long(self, code, qty, usertag=''):
        self.stra_set_position(code, self.stra_get_position(code) - qty, usertag)


class JointClock(BaseCtaStrategy):
    """原生回调边界捕获异常，归档前在 Python 主线程重新抛出。"""

    def __init__(self, settings, root, common):
        super().__init__(JOINT_CTA_STRATEGY)
        self.period = settings['period']
        members = [settings, *settings['members']]
        self.codes = list(dict.fromkeys(code for member in members for code in member['instruments']))
        products = json.loads((common/'qmt_commodities.json').read_bytes())
        rules = {}
        for code in self.codes:
            parts = code.split('.')
            if len(parts) != 3 or not parts[2].isdigit() or parts[1] not in ('STK', 'ETF'):
                raise ValueError(f'无效现货代码：{code}')
            exchange, product, _ = parts
            rule = products.get(exchange, {}).get(product)
            if not rule:
                raise ValueError(f'缺少现货合约规则：{code}')
            rules[code] = dict(rule, taxable=product == 'STK')
        self.portfolio = Portfolio(settings, rules)
        folders = discover_strategies(root)
        self.members = []
        self.stamp = 0
        self.error = None
        for member in members:
            key = member['strategy']
            manifest = StrategyManifest(folders[key], key, 'backtest')
            raw = json.dumps(manifest.data, ensure_ascii=False, sort_keys=True, separators=(',', ':'))
            if manifest.version != member['strategy_version'] or sha256(raw.encode()).hexdigest() != settings['manifests'][key]:
                raise ValueError(f'缺少冻结版本的策略清单：{key}')
            context = MemberBacktestContext(self, member)
            strategy = instantiate_user_strategy(manifest, member, lot=rules[context.codes[0]]['minlots'])
            self.members.append((strategy, context))

    def select_clock(self, timelines):
        """ABI 12 仅调度主线；只比较时间标签，价格由 WT 按回放时点提供。"""
        import numpy as np
        self.main = max(self.codes, key=lambda code: len(timelines[code]))
        main = timelines[self.main]
        for code, labels in timelines.items():
            if code != self.main and not np.isin(labels, main, assume_unique=True, kind='sort').all():
                raise ValueError('ABI 12 需要一条覆盖全组交易时点的主线，标的交错缺线，请缩短区间或调整成员')

    def on_init(self, context):
        self.context = context
        try:
            for strategy, member in self.members:
                strategy.on_init(member)
        except Exception as exc:
            self.error = exc

    def on_calculate(self, context):
        if self.error:
            return
        try:
            bars = {code: context.stra_get_bars(code, self.period, 1, isMain=code == self.main)
                    for code in self.codes}
            times = {code: int(series.bartimes[-1]) for code, series in bars.items()
                     if series is not None and len(series.closes)}
            daily = self.period == 'd1'
            stamp = context.stra_get_date() * 10000 + (1500 if daily else context.stra_get_time())
            label = stamp // 10000 if daily else stamp
            fresh = {code: bars[code] for code, when in times.items() if when == label}
            if stamp <= self.stamp or self.main not in fresh:
                return
            self.stamp = stamp
            self.portfolio.match(stamp, {code: float(series.opens[-1]) for code, series in fresh.items()})
            self.targets = {}
            for strategy, member in self.members:
                if all(code in fresh for code in member.codes):
                    strategy.on_calculate(member)
            self.portfolio.decide(stamp, self.targets)
            self.portfolio.mark(stamp, {code: float(series.closes[-1]) for code, series in fresh.items()})
        except Exception as exc:
            self.error = exc


def publish(directory, settings, report):
    """复用原生归档的元单位 CSV；明细 JSON 保留整数厘。"""
    directory.mkdir(exist_ok=True)
    (directory/PORTFOLIO_FILE).write_text(json.dumps(dict(snapshot=settings, **report), ensure_ascii=False), encoding='utf8')
    with (directory/'funds.csv').open('w', newline='', encoding='utf8') as stream:
        writer = csv.writer(stream)
        writer.writerow(['date', 'closeprofit', 'positionprofit', 'dynbalance', 'fee'])
        for day, row in report['curve'].items():
            writer.writerow([day, (row['realized'] + row['fees']) / 1000, row['unrealized'] / 1000,
                             row['pnl'] / 1000, row['fees'] / 1000])
    with (directory/'trades.csv').open('w', newline='', encoding='utf8') as stream:
        writer = csv.writer(stream)
        writer.writerow(['code', 'time', 'direct', 'action', 'price', 'qty', 'tag', 'fee', 'barno'])
        for index, trade in enumerate(report['trades'], 1):
            writer.writerow([trade['code'], trade['time'], 'LONG', 'OPEN' if trade['side'] == 1 else 'CLOSE',
                             trade['price'] / 1000, trade['filled'], 'group', trade['fee'] / 1000, index])


def main():
    parser = argparse.ArgumentParser()
    for arg in ('settings', 'strategy-root', 'market-data-config'):
        parser.add_argument('--' + arg, type=Path, required=True)
    args = parser.parse_args()
    check_backtest()
    settings = json.loads(args.settings.read_bytes())
    args.start, args.end = (date.fromisoformat(settings[key]) for key in ('start', 'end'))
    demos = args.strategy_root/'wtpy_demos'
    common = demos/'common'
    clock = JointClock(settings, args.strategy_root, common)
    spec = dict(engine='cta', backtest=dict(market_data=dict(mode='wt_local', adjustment='none')))
    with backtest_run(clock.name()) as output, chdir(output):
        engine = WtBtEngine(EngineType.ET_CTA, logCfg=str(common/'logcfgbt.yaml'), outDir=str(output))
        try:
            timelines = {} if len(clock.codes) > 1 else None
            configure_backtest(engine, spec, dict(settings, instruments=clock.codes), args, output,
                               assets=demos/'cta', timelines=timelines)
            if timelines is None:
                clock.main = clock.codes[0]
            else:
                clock.select_clock(timelines)
                timelines.clear()
            engine.commitBTConfig()
            engine.set_cta_strategy(clock, persistData=False)
            engine.run_backtest(bAsync=False, bNeedDump=False)
            if clock.error:
                raise clock.error
        finally:
            engine.release_backtest()
        publish(output/clock.name(), settings, clock.portfolio.report())


if __name__ == '__main__':
    main()
