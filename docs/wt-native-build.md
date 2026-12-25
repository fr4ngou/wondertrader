# WT 原生构建、升级与验收

工程使用上游 WT `08b230dd` 和固定 SHA-256 的 wtpy 0.9.9.3。在线、回测、WtMonSvr、QuoteFactory 和归档助手使用同一批产物。工程构建从 [src/QmtAdapters/native](../src/QmtAdapters/native/CMakeLists.txt) 组织依赖和目标，保留 WT 原有源码及其构建文件。只更新观衡的行情路径与采集配置时，已匹配的 ABI 12 运行包可以继续使用。

## Windows x64

在工程根目录用 PowerShell 运行。需要 Git、Python 3.12 x64 和 Visual Studio 2022 或更新的 Build Tools（含桌面 C++、Windows SDK）。如需编译 Go 策略宿主 `wtgo`，另需 Go 1.25+ 与 MinGW-w64（`gcc`，不支持 MSVC `cl.exe`）。新机完整部署见 [QMT 接入](qmt-setup.md)。第一次构建需要网络，下载包与编译缓存均在工程的 `build/` 下。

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
| `.\scripts\build.cmd wtgo` | 编译统一 Go 策略宿主 `build/wtgo/wtgo.exe`、生成 `manifest.json` 并执行 `abi-check`（见[Go 策略开发指南](go-strategy-guide.md)） |
| `.\scripts\build.cmd check` | 复查安装、服务配置、示例回测和模拟 QMT 通道（若已构建 `wtgo.exe` 则同时执行 `wtgo abi-check`） |

只更新策略 Python 文件时重启对应进程即可。切换构建类型会替换整个运行目录，未选组件不会残留。

核心版和全量版均可离线验证。以下命令核对 CTA 和 HFT 的历史目录、复权与原生回放。

```powershell
& .\build\wtpy\Scripts\python.exe -IB .\tests\integration\qmt_cpp_adapters\wtpy_local_history.py
& .\build\wtpy\Scripts\python.exe -I -B .\tests\integration\qmt_cpp_adapters\wtpy_bt_range_history.py --native
```

可用以下命令验证受管配置、示例回测、本机模拟通道和 DSB 读写。

```powershell
.\scripts\build.cmd check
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
"$PY" -B tests/integration/qmt_cpp_adapters/wtpy_local_history.py
"$PY" -B tests/integration/qmt_cpp_adapters/wtpy_bt_range_history.py --native
"$PY" -IB tests/integration/qmt_cpp_adapters/windows_collection.py storage --helper build/wt-native/runtime/libWtDtHelper.so
```

原生 TestUnits 中部分测试依赖外部共享内存和预置目录。全量构建后可在空临时目录运行 `TestUnits --gtest_filter=test_codehelper.*:test_fmt.*:test_utils.*:test_wtsvariant.*:test_replayer_fee.*`，将标准输入指向空设备。Windows 需先把运行目录加入 PATH。

## 构建入口和产物

[适配层构建入口](../src/QmtAdapters/native/CMakeLists.txt) 统一组织各个原生子工程，包括 [QMT SDK 和插件](../src/QmtAdapters/CMakeLists.txt)。`WT_CORE_ONLY=ON` 选择核心版。独立使用 CMake 时可按需关闭 `WT_BUILD_QMT`、`WT_BUILD_RUNNERS`、`WT_BUILD_BROKERS`、`WT_BUILD_UFT`、`WT_BUILD_TESTS`，通过 `cmake --install` 收集产物。工程 Wheel 入口只接受完整的核心版或全量版。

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
- `--offline` 使用已有依赖前缀和缓存。新机器需先备齐依赖、[源码归档](../src/QmtAdapters/native/cmake/sources.txt) 和官方 Wheel，可用 `--source-wheel` 指定原包。
- `--dependency-prefix` 使用已有的兼容依赖目录。Linux 还可用 `--system-deps` 选择宿主工具链，需自行提供 CMake 3.24+、Ninja、Boost filesystem/thread、RapidJSON、Protobuf、gRPC、SQLite 和传递依赖，运行时保持系统库兼容。
- `--output` 选择独立构建目录。省略 `--python` 时只生成运行包和 Wheel，请使用新的输出目录。给出 `--python` 时需要指向目标虚拟环境的解释器。不要对生产解释器指定临时构建的输出目录。

默认依赖见 [Windows 锁](../scripts/project_support/qmt_build_deps_win64.txt) 和 [Linux 锁](../scripts/project_support/qmt_build_deps_linux64.txt)。yaml-cpp、LMDB、Zstandard、GoogleTest 使用仓库内的源码。原生库、下载缓存、Wheel 和测试产物均留在 build 下，不提交到 Git。

## 版本与兼容性

[打包器](../scripts/project_support/wtpy_package.py) 保留官方 Python 层和许可证，移除上游所有平台的二进制，按相同目录结构装入本次动态库。Runner 和测试程序仅放运行目录。Python 3.12 使用 pandas 2.2.3。封装与本仓库原生声明间有以下差异，打包时对锁定版本做精确适配，任何预期片段变动都中止构建。

- 在线仅使用原生历史注册入口，历史回调向 Porter 返回实际成功状态。
- SEL 订阅传上下文 ID，在线取线将回调作为第五个参数传给 Porter。
- CTA、SEL 和 HFT 在在线取线、取 Tick 的回调内复制数据。Python 持有的 NumPy 数组不依赖 C++ 切片或 DMB 映射的寿命。HFT 的逐笔和盘口切片也保留独立副本。
- 同步 WtDtServo 查询初始化时传两个空回调。
- 消息队列创建服务端时显式传入 confirm 参数。
- 原生回测 Porter 未导出 `feed_adj_factors`，回测使用本地因子文件。

`manifest.json` 保存 Git 信息（可取得时）、构建类型、平台、工具链、依赖来源和各文件 SHA256。Wheel 携带同一份清单。[验收脚本](../scripts/project_support/wt_native_verify.py) 核对安装路径、库文件、C 导出与五种结构体的大小和关键字段偏移。发布失败时恢复被替换的旧运行包和 Python 包。验收通过后才清理临时备份。升级前仍建议保留上一版配套 Wheel、运行包和验收凭证，以便部署后整套回退。

运行包要求 `wtpy_abi_revision=12`。切换 ABI 时运行库、插件和工程版 wtpy 必须成套重建。

WT 原生目录恢复到 `08b230dd`。QMT 插件在适配层自行管理跨线程传递的行情与回报对象。原生 HFT 切片仅在有效期内使用，跨回调留存需自行复制。升级步骤见 [在线取线与原生库升级](qmt-setup.md#在线取线与原生库升级)。

独立使用 WtPorter 的原生历史回调时，在 `config_porter` 前串行注册并保持回调对象存活。默认策略不注册历史回调。

QMT 插件保留 WT 的标准工厂和释放入口、通道状态及受控停机接口。已删除未接入正式运行链路的模拟后端及 `bindQmtParserBackend`、`pumpQmtParser`、`bindQmtTraderBackend`、`pumpQmtTrader`。仓库外仍调用这些接口的测试工具需改用标准工厂和模拟 RPC 服务，参见[插件联调测试](../tests/integration/qmt_cpp_adapters/plugin_rpc.py)。

原来的默认 `build/qmt-adapters/runtime` 路径会在受管策略和服务配置升级时迁移。自定义目录需部署完整运行包，保留 manifest.json，并核对策略的三个库路径、采集 binaries 和 data_helper。

已有账户、QMT Agent 配对和 DSB 历史数据不随构建改写。
