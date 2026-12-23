"""回测成功后发布整份运行目录。原生 CSV 只写一次。"""
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import json
import os
import sys
from pathlib import Path
from uuid import uuid4
from time import monotonic


JOINT_CTA_STRATEGY = 'joint_cta'
PORTFOLIO_FILE = 'portfolio.json'


def check_backtest():
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src/QmtAdapters'))
    from native_runtime import check_wheel
    check_wheel('WtBtPorter', 'WtDtHelper', 'WtDataStorage', 'WtMsgQue')


def _write_record(path, contents):
    temporary = path.with_suffix(".tmp")
    with temporary.open("w", encoding="utf-8") as stream:
        stream.write(contents)
        stream.flush()
        os.fsync(stream.fileno())
    temporary.replace(path)


@contextmanager
def backtest_run(strategy):
    """独占创建本次目录；完成前保留运行标志，避免展示半份结果。"""
    root = os.environ.get("GUANHENG_BACKTEST_ARCHIVE_ROOT") or Path(__file__).resolve().parents[1]/"build/backtests"
    stamp = datetime.now(timezone(timedelta(hours=8))).strftime("%Y%m%d-%H%M%S-%f")
    if not strategy or strategy in (".", "..") or Path(strategy).name != strategy:
        raise ValueError("策略名须为单个目录名")
    root = Path(root).resolve()
    final = root/strategy/(stamp + "-" + uuid4().hex[:12])
    relative = final.relative_to(root).as_posix()
    receipt = os.environ.get("GUANHENG_BACKTEST_JOB_RECEIPT")
    if receipt:
        target = Path(receipt).resolve()
        if target.parent.parent != root/".jobs" or target.name != "archive.txt":
            raise ValueError("回测任务回执不在归档根目录内")
        stage = final.with_name("." + final.name)
        stage.mkdir(parents=True, exist_ok=False)
        (stage/".wtpy-running").touch(exist_ok=False)
        _write_record(stage/".guanheng-job.json", json.dumps(dict(key=target.parent.name, relative=relative)))
        _write_record(target.parent/"output.json", json.dumps(dict(relative=relative)))
        stage.rename(final)
    else:
        final.mkdir(parents=True, exist_ok=False)
        (final/".wtpy-running").touch(exist_ok=False)
    # Windows 回测退出前日志仍可能持有打开的句柄；发布只需移除自己的运行标志。
    pending = final / ".wtpy-running"
    try:
        yield final
        native = final/strategy
        if not (native/"funds.csv").is_file():
            raise RuntimeError("所选时段没有生成资金记录，请核对本地可回放行情和 WT 输出")
        with (native/"funds.csv").open(encoding="utf-8-sig") as funds:
            if not next(funds, None) or not any(line.strip() for line in funds):
                raise RuntimeError("所选时段没有已结算的资金记录，请核对历史数据覆盖范围")
        # WT 固定追加策略名。引擎释放后把原件归到运行目录，同卷移动保留文件内容。
        files = list(native.iterdir())
        if any((final/file.name).exists() for file in files):
            raise FileExistsError("WT 输出与运行目录中的文件重名")
        for file in files:
            file.rename(final/file.name)
        native.rmdir()
        pending.unlink()
        if receipt:
            _write_record(Path(receipt), relative)
    except BaseException:
        print("未完成的回测保存在", final)
        raise
    print("回测结果", final)


class ReplayTrace:
    """只采集 WT 实际回放给策略的原价，进度文件不参与回测结算。"""
    MAX_ROWS = 24000

    def __init__(self, output, period, *, capital=None):
        self.output = output
        self.period = period
        self.bars = {}
        self.count = 0
        self.points = {}
        self.next_sample = 0
        self.capital = float(capital) if capital is not None else None
        self.daily = period not in ('m1', 'm5', 'tick')
        self.job = json.loads((output/'.guanheng-job.json').read_bytes())['key'] if (
            output/'.guanheng-job.json').is_file() else None

    @staticmethod
    def _aggregate(series, stamp, prices):
        if stamp in series:
            row = series[stamp]
            row[1] = max(row[1], prices[1])
            row[2] = min(row[2], prices[2])
            row[3] = prices[3]
        else:
            series[stamp] = list(prices)

    def bar(self, context, code, stamp, prices):
        stamp = str(stamp)
        key = stamp[:8] if self.daily else stamp
        series = self.bars.setdefault(code, {})
        if key not in series:
            self.count += 1
        self._aggregate(series, key, prices)
        # 限制前端单份报告的分钟数据量，超限后用同一回放的首开、最高、最低、末收。
        if not self.daily and self.count > self.MAX_ROWS:
            self.daily = True
            for name, rows in self.bars.items():
                daily = {}
                for minute, values in rows.items():
                    self._aggregate(daily, minute[:8], values)
                self.bars[name] = daily
        if self.job and monotonic() >= self.next_sample:
            self.next_sample = monotonic() + .5
            try:
                hft = self.period == 'tick'
                value = context.stra_get_position_profit(code) if hft else context.stra_get_fund_data(0)
                metric = 'floating' if hft else 'net'
                if not hft and self.capital is not None:
                    metric = 'equity'
                    value += self.capital
                self.points[stamp] = float(value)
                if len(self.points) > 300:
                    del self.points[next(iter(self.points))]
                data = dict(job=self.job, metric=metric, points=list(self.points.items()))
                _write_record(self.output/'replay-progress.json', json.dumps(data, allow_nan=False))
            except (AttributeError, OSError, ValueError, TypeError):
                # Windows 读端短暂占用时，下一次采样会重新发布。
                self.points.pop(stamp, None)

    def sample_progress(self, context, code: str = '') -> None:
        if not self.job or monotonic() < self.next_sample:
            return
        self.next_sample = monotonic() + .5
        try:
            get_d = getattr(context, 'stra_get_date', None)
            get_t = getattr(context, 'stra_get_time', None)
            d_val = int(get_d()) if callable(get_d) else 0
            if d_val <= 0:
                return
            if self.daily or not callable(get_t):
                stamp = f'{d_val:08d}'
            else:
                stamp = f'{d_val:08d}{int(get_t()):04d}'
            hft = self.period == 'tick'
            value = context.stra_get_position_profit(code) if hft else context.stra_get_fund_data(0)
            metric = 'floating' if hft else 'net'
            if not hft and self.capital is not None:
                metric = 'equity'
                value += self.capital
            self.points[stamp] = float(value)
            if len(self.points) > 300:
                del self.points[next(iter(self.points))]
            data = dict(job=self.job, metric=metric, points=list(self.points.items()))
            _write_record(self.output/'replay-progress.json', json.dumps(data, allow_nan=False))
        except (AttributeError, OSError, ValueError, TypeError):
            pass

    def tick(self, context, code, tick):
        price = tick['price']
        if price > 0:
            self.bar(context, code, tick['action_date']*10000 + tick['action_time']//100000, [price]*4)

    def finish(self):
        if not self.bars:
            return
        data = dict(period='d1' if self.daily else self.period,
                    series={code: [[stamp, *row] for stamp, row in rows.items()] for code, rows in self.bars.items()})
        _write_record(self.output/'replay-bars.json', json.dumps(data, allow_nan=False, separators=(',', ':')))
