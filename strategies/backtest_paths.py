"""回测成功后发布整份运行目录。原生 CSV 只写一次。"""
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
from uuid import uuid4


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
