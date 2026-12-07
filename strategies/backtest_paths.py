"""回测成功后发布整份运行目录。原生 CSV 只写一次。"""
from contextlib import contextmanager
from datetime import datetime
import os
from pathlib import Path
from uuid import uuid4


@contextmanager
def backtest_run(strategy):
    """独占创建本次目录；完成前保留运行标志，避免展示半份结果。"""
    root = os.environ.get("GUANHENG_BACKTEST_ARCHIVE_ROOT") or Path(__file__).resolve().parents[1]/"build/backtests"
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    if not strategy or strategy in (".", "..") or Path(strategy).name != strategy:
        raise ValueError("策略名须为单个目录名")
    final = Path(root).resolve()/strategy/(stamp + "-" + uuid4().hex[:12])
    final.mkdir(parents=True, exist_ok=False)
    # Windows 回测退出前日志仍可能持有打开的句柄；发布只需移除自己的运行标志。
    pending = final / ".wtpy-running"
    pending.touch(exist_ok=False)
    try:
        yield final
        native = final/strategy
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
        receipt = os.environ.get("GUANHENG_BACKTEST_JOB_RECEIPT")
        if receipt:
            target = Path(receipt)
            temporary = target.with_suffix(".tmp")
            temporary.write_text(final.relative_to(Path(root).resolve()).as_posix(), encoding="utf-8")
            temporary.replace(target)
    except BaseException:
        print("未完成的回测保存在", final)
        raise
    print("回测结果", final)
