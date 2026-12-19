# WT 原生构建、升级与验收

观衡使用本工程编译的 WT 引擎和数据组件。Python 层来自固定 SHA256 的 wtpy 0.9.9.3。在线策略、回测、WtMonSvr、QuoteFactory 和归档助手使用同一批产物。改动 `WtCore` 后需重建并重启策略，改动 `WtBtCore` 后新启动的回测会使用更新的内核。

## Windows x64

在工程根目录用 PowerShell 运行。需要 Git、Python 3.12 x64 和 Visual Studio 2022 或更新的 Build Tools（含桌面 C++、Windows SDK）。新机完整部署见 [QMT 接入](qmt-setup.md)。第一次构建需要网络，下载包与编译缓存均在工程的 `build/` 下。

```powershell
.\scripts\setup.cmd
.\scripts\build.cmd
.\scripts\build.cmd check
```

`setup.cmd` 准备 Python 依赖和协议桩。构建先生成原生运行包和 Wheel，验收通过后才用新环境初始化监控与服务配置。已部署机器切换前，在观衡停止在线策略、回测和采集等基础服务，从托盘退出启动器，确保 DLL 已释放。不要在活动进程中替换二进制。

| 按需执行 | 范围 |
|---|---|
| `.\scripts\build.cmd native` | 全量构建、安装与校验。已有构建目录由 Ninja 增量编译 |
| `.\scripts\build.cmd native-core` | 只发布观衡运行必需的组件和 ABI 探针 |
| `.\scripts\build.cmd adapters` | 兼容原有命令，等同于 native |
| `.\scripts\build.cmd guanheng` | 已安装匹配的原生包后单独更新观衡 |
| `.\scripts\build.cmd check` | 复查安装、服务配置、示例回测和模拟 QMT 通道 |

只更新策略 Python 文件时重启对应进程即可。切换构建类型会替换整个运行目录，未选组件不会残留。全量版还可执行以下离线验证，不连接券商。

```powershell
& .\build\wtpy\Scripts\python.exe -I -B .\tests\integration\qmt_cpp_adapters\windows_mock.py
& .\build\wtpy\Scripts\python.exe -B .\tests\integration\qmt_cpp_adapters\windows_collection.py storage
```

## Linux x86_64

使用支持 C++17 的 GCC、binutils、ldd、Git、Python 3.12 和 venv，主机时区设为北京时间。以下为原生组件与策略环境的构建命令。QMT 终端仍在 Windows 上运行。仅支持当前平台的本机构建。

```sh
python3.12 -m venv build/wtpy
PY="$PWD/build/wtpy/bin/python"
"$PY" -m pip install -r scripts/project_support/wtpy-requirements.txt
"$PY" -B src/QmtAdapters/proxy/generate.py --output build/qmt-stubs
"$PY" -IB scripts/project_support/wt_native_build.py --python "$PY" --jobs 4
```

构建完成后，在**启动策略、监控或测试进程之前**配置运行环境。使用服务管理器时在该服务的启动环境里做同样设置。锁定的 gRPC 可能需要比宿主系统更新的 `libstdc++.so.6`。若 Python 已经加载旧的 C++ 运行库，需重启对应进程。

```sh
export TZ=Asia/Shanghai
export LD_LIBRARY_PATH="$PWD/build/wt-native/runtime${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}"
PY="$PWD/build/wtpy/bin/python"
"$PY" -IB scripts/project_support/wt_native_verify.py --runtime build/wt-native/runtime
"$PY" -B tests/integration/qmt_cpp_adapters/wtpy_range_history.py
```

全量版原生单测通过 `build/wt-native/runtime/tests/TestUnits` 运行。测试会在当前目录创建数据库和共享文件，请在空临时目录执行并将标准输入指向空设备。在 Windows 手工启动 tests 下的 EXE 前，将 runtime 放到当前进程 PATH 首位。其他独立 Test、Runner 可能读取运行配置，勿在交易工作目录批量启动。

## 构建入口和产物

[根 CMake](../src/CMakeLists.txt) 统一组织各个原生子工程，包括 [QMT SDK 和插件](../src/QmtAdapters/CMakeLists.txt)。`WT_CORE_ONLY=ON` 选择核心版。独立使用 CMake 时可按需关闭 `WT_BUILD_QMT`、`WT_BUILD_RUNNERS`、`WT_BUILD_BROKERS`、`WT_BUILD_UFT`、`WT_BUILD_TESTS`，通过 `cmake --install` 收集产物。工程 Wheel 入口只接受完整的核心版或全量版。

| 位置 | 作用 |
|---|---|
| `build/wt-native/dependencies/` | 依赖包、编译工具和校验过的源归档 |
| `build/wt-native/cmake/` | CMake、Ninja 中间产物和静态库 |
| `build/wt-native/runtime/` | QuoteFactory、WT 动态库、QMT SDK 和插件、依赖库、manifest.json |
| `build/wt-native/runtime/tests/` | 结构体检查工具，全量版另含原生单测和 QMT 探针 |
| `build/wt-native/wheels/` | 生成的 `wtpy-0.9.9.3+gh.<摘要>` 平台包及 upstream 缓存 |
| `build/wtpy/` | 观衡策略和监控 Python 环境 |

核心版包含实盘与回测 Porter、WtDataStorage、WtDtHelper、WtMsgQue、WtExeFact、WtRiskMonFact、QuoteFactory 和三个 QMT 原生库。全量版还编译原根工程登记的行情与交易插件、合约加载器、WtDtServo、WtDtPorter、WtExecMon、UFT、Runner、性能测试和原生测试。策略进程仍按配置加载插件。

**厂商 SDK 需单独部署。** 全量构建会编译 CTP、XTP、FEMAS 等 WT 适配器。Wheel 不携带闭源厂商 SDK。启用对应通道前，按该插件的加载路径和厂商要求部署匹配架构的 SDK 及依赖，核对工厂函数再启动。部分历史插件对缺失 SDK 没有防护。只使用 QMT 时无需安装这些 SDK。

[构建脚本](../scripts/project_support/wt_native_build.py) 支持以下参数。

- `--core` 和 `--jobs N` 控制范围与并行度。
- `--offline` 使用已有依赖前缀和缓存。新机器需先备齐依赖、[源码归档](../src/cmake/sources.txt) 和官方 Wheel，可用 `--source-wheel` 指定原包。
- `--dependency-prefix` 使用已有的兼容依赖目录。Linux 还可用 `--system-deps` 选择宿主工具链，需自行提供 CMake 3.24+、Ninja、Boost filesystem/thread、RapidJSON、Protobuf、gRPC、SQLite 和传递依赖，运行时保持系统库兼容。
- `--output` 选择独立构建目录。省略 `--python` 时只生成运行包和 Wheel，请使用新的输出目录。给出 `--python` 时需要指向目标虚拟环境的解释器。不要对生产解释器指定临时构建的输出目录。

默认依赖见 [Windows 锁](../scripts/project_support/qmt_build_deps_win64.txt) 和 [Linux 锁](../scripts/project_support/qmt_build_deps_linux64.txt)。yaml-cpp、LMDB、Zstandard、GoogleTest 使用仓库内的源码。原生库、下载缓存、Wheel 和测试产物均留在 build 下，不提交到 Git。

## 版本与兼容性

[打包器](../scripts/project_support/wtpy_package.py) 保留官方 Python 层和许可证，移除上游所有平台的二进制，按相同目录结构装入本次动态库。Runner 和测试程序仅放运行目录。Python 3.12 使用 pandas 2.2.3。封装与本仓库原生声明间有以下差异，打包时对锁定版本做精确适配，任何预期片段变动都中止构建。

- 在线 WtEngine 统一注册可选区间 Loader，封装中的固定窗口加载回调向 Porter 返回实际成功状态。
- SEL 订阅传上下文 ID，在线取线将回调作为第五个参数传给 Porter。
- 同步 WtDtServo 查询初始化时传两个空回调。
- 消息队列创建服务端时显式传入 confirm 参数。
- 回测 Porter 补齐原头文件已声明的 `feed_adj_factors` 导出。

`manifest.json` 保存 Git 信息（可取得时）、构建类型、平台、工具链、依赖来源和各文件 SHA256。Wheel 携带同一份清单。[验收脚本](../scripts/project_support/wt_native_verify.py) 核对安装路径、库文件、C 导出与五种结构体的大小和关键字段偏移。发布失败时恢复被替换的旧运行包和 Python 包。验收通过后才清理临时备份。升级前仍建议保留上一版配套 Wheel、运行包和验收凭证，以便部署后整套回退。

运行包清单要求 `wtpy_abi_revision=7`。升级时须重建原生运行包和工程版 wtpy Wheel。工程版 wtpy 将 [wtpy_range.py](../scripts/project_support/wtpy_range.py) 打入 Wheel。实现区间方法的 Loader 通过对应 Porter 的 `register_ext_data_loader_v2` 注册，并检查 K 线结构大小。回测版还支持通过 `feeder.suspended_days(days)` 交付已确认停牌的日期。传统 Loader 沿用 `register_ext_data_loader`，回测仍接受 `bAutoTrans`。C++ 扩展若实现或使用 `IDataReader`、`ICtaStraCtx`、`IHftStraCtx`、`IHisDataLoader` 或 `IBtDataLoader`，请随新版头文件一起重编。升级步骤见 [CTA 历史加载器](qmt-setup.md#注册-cta-历史加载器)。

直接使用 C 接口时，在 `config_porter` 前串行注册，所有注册的回调都要保留到引擎退出。配置生效后，v2 的再次注册会返回 false，旧的 void 入口也无法覆盖已启用的区间 Loader。C++ 传入的 `obj` 和 `feed` 仅供本次回调同步使用。

原来的默认 `build/qmt-adapters/runtime` 路径会在受管策略和服务配置升级时迁移。自定义目录需部署完整运行包，保留 manifest.json，并核对策略的三个库路径、采集 binaries 和 data_helper。

首次切换或更新 Porter、Reader 后，在启用八 ETF 之前按 [复权因子同步](qmt-market-collection.md#复权因子同步) 重新进行 510300 对账。已有账户、QMT Agent 配对和 DSB 历史数据不随构建改写。

通用 CTA 跨日需要带交易日切换接口的 WtPorter 和 WtDataStorage。可运行 `tests/integration/qmt_cpp_adapters/wtpy_cta_rollover.py`，通过同一进程的两个模拟交易日核对 `.dmb` 释放、首尾分钟线和归档刷新。
