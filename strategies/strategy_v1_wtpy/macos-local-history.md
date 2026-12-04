# 在 Mac 用本地历史数据回测八 ETF 策略

本例在 Mac 运行 `strategy_v1_wtpy`。输入是一份保存在本机的八 ETF 冻结归档。示例启动一个仅监听回环地址的只读历史服务，从归档中取未复权日线，经原生 WtBtPorter 加载，再由 wtpy 运行策略。行情服务随本次回测退出。整个过程可以离线运行，无需启动无影或登录 QMT。

## 1. 选择输入和目录

在仓库根目录打开 zsh。把尖括号里的值换成本机绝对路径。已有下述环境的机器可以直接从第 3 步开始。

```zsh
REPO="$(git rev-parse --show-toplevel)"
DEMO="$REPO/strategies/strategy_v1_wtpy"
WORK="$REPO/.qmt-runtime/mac-local-history"
FROZEN='<本机八ETF冻结输入目录>'
ARCHIVE_ROOT='<观衡 Web 配置的 backtest_archive_root 绝对路径>'
mkdir -p "$WORK"
python3 -B "$DEMO/run_archive.py" --archive "$FROZEN" --inspect-only
```

`FROZEN` 需要包含同一次研究回放的六个文件：

| 文件 | 用途 |
|---|---|
| `input.json` | 八只 ETF 的原始日线、复权分析数据、辅助指标、初始资金与策略配置。历史服务从 `request.history.observations` 读取日线。 |
| `sessions.json`、`holidays.json` | 覆盖本次窗口的交易时段和休市日。 |
| `commodities.json`、`contracts.json`、`fees.json` | 产品、合约及模拟成交费用。 |

可以从已有研究回放目录复制这六个文件。检查输出中的 `symbols`、`schedule_dates`、`first_day`、`last_day`。选择足以完成策略百日预热的窗口。只有 `funds.csv`、`trades.csv` 的结果归档不能作为行情输入；单只 ETF 的 OHLCV 文件也缺少这套策略使用的其余证券、复权和辅助数据。

## 2. 首次准备 Python 与原生库

以下命令使用两个虚拟环境。历史服务运行 Python gRPC，策略使用 Python 3.12。原生库、策略 Python 和 C++ 依赖须为同一 CPU 架构。本例已用 x86_64 构建和 x86_64 Python 验证；Apple Silicon 复用这组构建时用 Rosetta 下的 x86_64 Python。

```zsh
WT_SRC='<本机 wtpy 源码目录>'
WT_BASE='<与原生库同架构的 Python 3.12 解释器>'
BUILD='<本项目 QMT 适配器的 Mac CMake 构建目录>'
PREFIX='<同架构原生依赖的安装前缀>'
PORTER="$BUILD/libWtBtPorter.dylib"

python3.11 -m venv "$WORK/history-env"
"$WT_BASE" -m venv "$WORK/wt-env"
HISTORY_PY="$WORK/history-env/bin/python"
WT_PY="$WORK/wt-env/bin/python"

"$HISTORY_PY" -m pip install -r "$REPO/src/QmtAdapters/proxy/requirements.txt"
"$HISTORY_PY" "$REPO/src/QmtAdapters/proxy/generate.py" --output "$WORK/sdk-python"
"$WT_PY" -m pip install 'numpy<3' 'pandas<3' PyYAML 'chardet<6' \
  "$REPO/integrations" "$REPO/strategies/strategy_core" \
  "$REPO/strategies/strategy_native" "$REPO/strategies/strategy_v1_wtpy" "$REPO/apps/wt_runtime"
```

已有匹配的 Porter 可以直接使用。首次构建需要 CMake 3.24+、Boost 1.85+、带 bundled fmt 头文件的 spdlog、RapidJSON、Protobuf 和 gRPC C++ 开发包（含 protoc 和 grpc_cpp_plugin）。依赖已装在 `PREFIX` 后，从仓库源码构建：

```zsh
WT_ARCH="$("$WT_PY" -c 'import platform; print(platform.machine())')"
cmake -S "$REPO/src/QmtAdapters" -B "$BUILD" -DCMAKE_BUILD_TYPE=Release \
  -DCMAKE_OSX_ARCHITECTURES="$WT_ARCH" -DCMAKE_PREFIX_PATH="$PREFIX" \
  -DQMT_BUILD_PORTERS=ON -DQMT_BUILD_PLUGINS=OFF
cmake --build "$BUILD" --target WtBtPorter --parallel
```

当前 wtpy 包装在 Mac 也按 `wrapper/linux/libWtBtPorter.so` 查找引擎。把 Mac 的 Mach-O 库复制到**独立的 wtpy 副本**，保留原始 wtpy 工程。运行时会验证加载的文件与 `--built-porter` 的 SHA-256 一致。

```zsh
mkdir -p "$WORK/site"
ditto "$WT_SRC/wtpy" "$WORK/site/wtpy"
cp "$PORTER" "$WORK/site/wtpy/wrapper/linux/libWtBtPorter.so"
export PYTHONPATH="$WORK/site:$WORK/sdk-python:$REPO/src/QmtAdapters:$REPO/connectors/qmt_shm/agent"
export DYLD_LIBRARY_PATH="$BUILD/sdk:$BUILD:$PREFIX/lib${DYLD_LIBRARY_PATH:+:$DYLD_LIBRARY_PATH}"
```

## 3. 回测并归档

在保留上述变量的同一终端执行。每次生成新的 `OUT`，多份报告可以共用一个 `ARCHIVE_ROOT`。本地启动器会临时生成回环服务的证书和 `loader.json`。

```zsh
OUT="$WORK/runs/$(uuidgen)"
"$HISTORY_PY" -B "$DEMO/run_local_history.py" \
  --archive "$FROZEN" --wt-python "$WT_PY" --built-porter "$PORTER" \
  --output "$OUT" --archive-root "$ARCHIVE_ROOT"
```

- `--archive` 选择本地行情和策略输入。终端开头会打印实际读取的 `input.json` 路径。
- `--output` 保存本次原生输出。选择一个尚不存在、与结果归档目录互不包含的目录。
- `--archive-root` 让运行完成后把资金和成交发布给观衡。只看本地 CSV 时可省略。
- 默认回放首个预热日之后的全部调度日。快速验证可追加 `--decision-days 2`，只调度最后两天，仍保留前面的历史供预热。零成交也可以是正常结果。

## 4. 看原生结果和观衡页面

```zsh
cat "$OUT/result.json"
head "$OUT/outputs_bt/resonance_v1/funds.csv"
head "$OUT/outputs_bt/resonance_v1/trades.csv"
```

`PASS` 后面的路径是本次摘要。核对 `calculated_days`、`funds_rows` 和 `trades_rows`。页面分别展示 `qmt_proxy` 读取接口和 `local_archive` 本地行情来源。可在报告中查看持仓、目标信号、平仓、逐日决策和运行参数。

传了 `--archive-root` 时，终端还会打印 `ARCHIVE <目录>/<运行 ID>`。打开**这台 Mac** 的观衡 Web，进入「回测」，选择 `resonance-regime-v1` 的对应报告。已安装 Web 的机器可按[观衡服务启停说明](../../docs/runbooks/runtime-operations.md#日常启停与工作台入口)启动，端口沿用自己的 Web 配置。页面找不到本次报告时，核对 Web 的 `backtest_archive_root` 与本次的 `ARCHIVE_ROOT` 是否指向同一目录。
