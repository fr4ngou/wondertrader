# 观衡移动端开发与验收

范围以 [v2.2 设计](guanheng-mobile-design.md) 和 [双端工作区改造表](guanheng-web-design.md#双端工作区改造表) 为准。电脑 Web、手机浏览器、Android 共用服务端。首期以 Android 真机验收为应用交付门槛。

## 设计复核后的开发顺序

| 阶段 | 开发范围 | 验收条件 |
| --- | --- | --- |
| 1A 本机统一登录 | 本机设置独立观衡凭据，接入会话、CSRF、登录页和管理 API，移除受管入口的票据。保留单独的本机开发命令 | 匿名请求读不到业务、管理或下载。两个独立浏览器会话可分别登录并使用相同 API。注销、改密、重启使对应会话失效。策略预览仍核对原会话和页面 |
| 1B HTTPS 与监听迁移 | 配置监听地址、来源和证书。拆分启动器内部通道，完成版本固定、停机核对、激活和回退 | 验证回环升级、指定网卡、所有网卡、端口冲突、证书错误、并发激活及回退。用两台不同设备测试 HTTPS 和跨源拒绝 |
| 2 手机 Web 业务 | 改造导航、图表、账户、交易记录、策略、回测、市场观察、状态与管理。加入任务提交后掉线恢复 | 关闭电脑浏览器，仅用触屏走完九个工作区与七组管理操作，覆盖返回、筛选、表单、配置发布、未知任务回执和会话过期 |
| 3 原生 Android | 复用登录及业务 API，逐个实现行情、策略、回测、账户和设置的手机交互 | 本机模拟器逐页验证业务流程，再用真机验证正式服务、锁屏、杀进程、切网和远程服务失联 |
| 4 受管部署验收 | 补齐首次设置、升级、版本与回退操作说明 | Windows 受管安装实测，既有部署升级保留业务配置。使用模拟或只读数据验收，策略控制用模拟通道核验 |

## 启动开发时确认的约定

- 原托盘探活、业务活动核对与用户端口共用监听。首批实现把这两项移到独立的动态回环端口，完成用户与进程路由的隔离。阶段 1B 还需要实现 TLS 监听、地址迁移和恢复。
- 受管模式在服务器本机通过交互式命令设置或重置观衡凭据。命令行不接收密码参数。首次未设置时展示操作指引，业务仍要求登录。独立开发入口继续限制在回环。
- 登录前令牌用一次性挑战，登录后写请求用会话防伪令牌。查询、轮询和事件流不续期。可见页面的用户主动交互可以续期，按服务器会话期限裁决。
- 路由回退前识别内部和 API 地址。保留所有业务许可、模拟与实盘控制开关，运行控制继续检查组、版本、账户与任务状态。

## 首批本机验收

| 验收项 | 实测结果 |
| --- | --- |
| 用户入口 | 模拟部署通过匿名拒绝、同源登录、CSRF 拦截、会话超时、改密、当前登录退出、全部设备退出和重启后重新登录 |
| 进程入口 | 启动器按配置版本启动，通过私有记录核验独立回环端口。两端口互相拒绝对方的路由，受管服务停机核对仍可执行 |
| 浏览器 | Chromium 桌面与 390 像素触屏视口使用独立会话，实测登录、打开系统管理和退出全部设备 |
| 自动回归 | 前端构建通过，前端全量 1,030 项通过，管理器及策略控制、监控回归 69 项通过 |
| 原生回放 | 另行补跑 ETF 与 HFT 两项。本机 wtpy 环境携带 Linux `libWtBtPorter.so`，macOS 无法加载，待在支持该原生引擎的部署环境验收 |
| 待验证 | 正式数据源和手机真机网络仍需验收。阶段 1B 待完成远程 HTTPS、可配置监听、激活与回退 |

当前版本的首次设置和启动命令见[观衡启动器操作手册](../apps/guanheng_manager/README.md)。

## 无影 Windows 网页验收

在工程目录执行 `scripts\check-gh-browser.cmd`。脚本用工程已有的 Node 构建前端，在临时目录和随机回环端口启动模拟 Server，用本机 Chrome 验收并结束模拟进程。报告和截图保存在 `build\guanheng-browser-check\`。

2026 年 12 月 16 日，在无影 Windows 上验证了 `0a7dd4b7`。1440 像素桌面视口和 390 像素触屏视口均通过登录、匿名管理接口拒绝、缺少防伪令牌的写入拒绝和退出全部设备。九个工作区路由均可打开，七个管理分组均可切换，测量时未出现整页横向滚动。

触屏截图里全局导航与管理分组在首屏叠放，留给表单的空间较少。阶段 2 优先压缩导航占用，再验收表单、图表和业务操作。模拟验收没有连接实际 QMT 或切换原有运行实例，手机真机跨网络访问仍需阶段 1B。

## Android 早期原型模拟器验收（历史记录）

以下结果来自已退役的 Android 外壳原型。现行 Android 的验收见下节。

| 项目 | 实测 |
| --- | --- |
| 构建 | Debug APK、未签名 Release APK、Android Lint 和三项地址校验单元测试通过 |
| 设备 | 本机 `Medium_Phone`（Android 16）安装 Debug APK，通过 `adb reverse` 连接隔离观衡服务 |
| 登录与导航 | 使用观衡统一登录进入系统管理，Android 系统返回可以退出管理分组并回到上一页 |
| 文件 | 实测配置保存到下载目录，校验文件内容，再从系统文件选择器导回模拟服务。当前沿用现有配置导入流程，差异预览仍待改造 |
| 服务器切换 | 切换到第二个端口后重新进入登录页，原会话无法查询新地址的会话接口 |
| 证书 | 测试服务提供未经信任的证书时，App 显示证书错误并阻止访问 |

## 原生 Android 模拟器验收

原生 Android 后续补齐 Web 功能的范围与验收条件见 [原生 Android 与 Web 功能对齐](specs/guanheng-android-web-parity.md)。

原生版在 `apps/guanheng/android-native` 构建。进度、测试结果和构建命令见 [原生 Android 工程说明](../apps/guanheng/android-native/README.md)。

### 0.3.0-debug 对齐开发与本地验收记录（2026-12-24）

- **交付分支/工作树**：`feat/guanheng-android-web-parity`（独立工作树 `/Users/lingjiu/code/trade/wondertrader-android-parity`，未改动主工作区 `master`）。
- **测试安装包**：`/Users/lingjiu/code/trade/wondertrader-android-parity/dist/guanheng-native-0.3.0-debug.apk`
  - 应用 ID：`io.guanheng.mobile.debug`
  - 版本：`0.3.0-debug`（`versionCode=3`），`minSdk=28`，`targetSdk=36`
  - 签名：Android Debug（APK Signature Scheme v2 校验通过，证书 DN `CN=Android Debug`，证书 SHA-256 `85ac8f55434371b5b23ec32ece79b9b762cb4653e0f09837f69942f380f3b89f`）
  - APK SHA-256：`0ff4a7b3abd1d41fe26c837b9ee80282d367138f5270f39e2218f6d338d62319`
- **已验证项**：
  - `:origin:test` 9/9 通过（`ServerOriginTest` 3 项、`ParityLogicTest` 6 项，覆盖自选重排、图表周期能力过滤、唯一归属匹配、策略组/成员/定时校验、区间补数校验、过滤器差异、Unicode 中文组名、文件名安全净化、密码长度校验）。
  - `lintDebug` 0 error / 31 warning（已消除 `DefaultLocale` 警告）。
  - `assembleDebug`、`apksigner verify --verbose --print-certs` 与 `aapt2 dump badging` 均通过。
  - 本地隔离 Guanheng Server 端到端 API 契约校验 10/10 通过（匿名拒绝 401、双会话 CSRF/续期、能力清单、回测正式目录/归档管理/任务、账户上下文/总览/归因、策略目录/控制、管理状态/配置版本冲突 400/导出导入往返、日志与诊断 ZIP、采集回执与区间任务、停机核对/恢复、`logout-all` 全端失效、改密后旧密失效与新密登录）。
  - 内部独立子 agent 代码审查完成并已修复全部 14 项问题（含 `normalized_status` 字段路径、目标记录字段名、非确定性 4xx 保留 `operation_id`、`reuseRegistration` 策略缺失保护、中文组名 Unicode 正则、观察指标定义嵌套路径、120 KiB 导入上限、分账空名防 `"null"`、任务详情跳转保留归档入口等）。
- **未验证/环境缺项**：
  - 本机无可用 Android 模拟器 AVD 且未连接真机（`adb devices` 为空），本次未执行真机/模拟器 UI 触屏点击、前后台切换、系统文件选择器弹窗及正式 HTTPS 域名实测。
  - 拟议能力（单策略自动建组、CTA 联合回测、跨模式复用参数方案）待服务端契约落地后跟进。
  - 全流程未连接真实 QMT 柜台、未执行实际交易、未推送或发布。

### 0.3.1-debug 闪退修复、Keystore 持久会话与模拟器全量验收记录（2026-12-24）

- **交付安装包**：`/Users/lingjiu/code/trade/wondertrader-android-parity/dist/guanheng-native-0.3.1-debug.apk`（`2.9 MB`）
  - 应用 ID：`io.guanheng.mobile.debug`（与 `0.3.0-debug` 相同，实测 `adb install -r` 原地覆盖升级成功）
  - 版本：`0.3.1-debug`（`versionCode=4`），`minSdk=28`，`targetSdk=36`
  - 签名：Android Debug（APK Signature Scheme v2 校验通过，证书 DN `C=US, O=Android, CN=Android Debug`，证书 SHA-256 `85ac8f55434371b5b23ec32ece79b9b762cb4653e0f09837f69942f380f3b89f`）
  - APK SHA-256：`8b20919b1e072d5f876ab0a63195b82797f111a27493bbe6c36ac18f94ea43cf`
- **「策略」闪退根因与修复**：
  - 在 `Medium_Phone`（Android 36, arm64）安装 `0.3.0-debug` 后登录并点击「策略」，`adb logcat -b crash` 捕获：`java.lang.ExceptionInInitializerError` at `ParityLogic.<clinit>(ParityLogic.java:17)`，根因为 `java.lang.IllegalArgumentException: UNICODE_CHARACTER_CLASS flag not supported`。Android ART/ICU 正则引擎不支持桌面 JVM 的 `Pattern.UNICODE_CHARACTER_CLASS` 标志。
  - 修复：改为 `Pattern.compile("[\\p{L}\\p{N}_ .+-]{1,48}")`（同时支持中文组名与 Android ART/JVM），并排查确认工程内无其他 `Pattern` 不兼容标志；同时修复模拟器中发现的 `controlData.group_id` 为 JSON `null` 时显示 `"null"` 的问题。
- **Keystore 持久会话恢复（无明文密码）**：
  - 新增 `SessionVaultCodec`（纯 JVM 编解码，3 项单测）与 `NativeSessionStore`（Android Keystore `AES/GCM/NoPadding` 256 位随机密钥，每次随机 12 字节 IV，128 位 GCM 标签，以 `SHA-256(origin)` 为槽键、规范化 `ServerOrigin` 为 AAD 绑定），仅加密保存服务端签发的不透明 `guanheng_user` 会话令牌，不保存密码、不记录明文。
  - 冷启动时先从 Keystore 解密并恢复 Cookie，调用 `GET /v1/auth/session` 向服务端核验并刷新有效 `csrf` 令牌后直接进入主界面；遇到 401/过期、显式退出、退出全部设备、改密、切换服务器时均同步清理 Keystore 槽位并重新认证。登录表单增加系统 `AUTOFILL_HINT_USERNAME` / `AUTOFILL_HINT_PASSWORD` 支持。
  - 独立复审修复 5 项意见：移除新代码中 `minSdk=28` 不兼容的 `String.isBlank()`；将 `onCreate` 首次会话恢复延迟到 `onResume` 避免回调竞态；补齐错误页 `更换服务器`/`重新登录` 清理路径；收紧令牌允许字符集；Keystore 加密异常自动重建密钥。
- **自动化检查**：
  - `:origin:test` **12/12** 通过（`ServerOriginTest` 3、`ParityLogicTest` 6、`SessionVaultCodecTest` 3）。
  - `lintDebug` **0 errors, 31 warnings**；`apksigner` v2 与 `aapt2 dump badging` 均通过。
- **模拟器实测结果（`Medium_Phone`, Android 36）**：
  - 原地覆盖升级：`0.3.0-debug (3)` → `0.3.1-debug (4)` `Success`。
  - 本地隔离服务（`http://127.0.0.1:19120`）：「策略」零崩溃且无 `"null"` 文案；`服务管理` 批量停服两阶段核对与 `恢复任务准入` 通过；`保存自启设置`（CSRF 写）通过；`guanheng_session_vault.xml` 仅含 `v1:...` 密文（无明文密码）；`am force-stop` 冷启动直达主界面并成功执行 CSRF 写入（配置版本 `2 → 3`）；服务端 `logout-all`、显式退出、`退出全部设备` 与 `切换服务器` 后冷启动均要求重新认证且密文槽位为空（`<map />`）。
  - 正式 HTTPS 站点（`https://gh.ling9.cc`，授权测试账号，全程严格只读且已脱敏、已退出测试会话、已清空模拟器数据并删除临时凭据文件）：登录成功、全部五栏及子页 `null_hits=0`、零崩溃。

#### 脱敏页面与按钮实测覆盖矩阵

| 工作区 / 页面 | 正式 HTTPS 只读实测（`gh.ling9.cc`） | 本地隔离服务实测（`127.0.0.1:19120`） | 未提交/受限说明 |
| --- | --- | --- | --- |
| 登录与会话 | `连接`、`登录`、TLS 校验、`退出当前设备`（清理测试会话） | `连接`、`登录`、强停冷启动自动恢复、服务端 `logout-all` 失效、显式退出、切换服务器 | 正式站未执行 `logout-all` 与改密 |
| 行情 · 自选/指数 | `自选`/`指数`/`持仓`/`市场观察`、`搜索`、`刷新行情`、`排序` 弹窗、`编辑排序` 弹窗关闭、`＋ 添加自选` 返回、`上证指数` 详情及 `分时`/`1分`/`5分`/`日K`/`周K`/`月K` 全周期 | 启动直达主屏渲染 | 自选排序保存未在正式站提交 |
| 行情 · 市场观察 | 指标目录、`筛选`、指标详情、`对比指标` 弹窗（优先 `上证指数`）、`导出 CSV`/`导出 JSON` 按钮可见 | — | 文件保存系统选择器未在正式站落盘；导出接口依赖服务端数据 |
| 策略 · 运行与控制 | `切换组` 弹窗、`运行日志`、`运行监控`（组合/策略/通道与全部面板）、`分账预览`、`过滤器` 只读核对、`预览启动` 按钮状态（禁用） | 零崩溃、零 `"null"` 显示、`启动未启用` 状态说明 | 正式站严禁启停策略/编辑或删除组合/保存过滤器 |
| 策略 · 我的策略/策略库 | 8 个工具入口可见，`运行与持仓`、`目标仓位`、`目标记录`（分页按钮按状态禁用）、`策略成交` 实测打开并返回，`策略库` 列表渲染 | 全部子页切换零崩溃 | 正式站未发起真实回测 |
| 回测 | `记录` 打开报告预览、`收益分析`/`逐日回放`/`成交记录`、`对比报告` 弹窗关闭、`归档报告` 确认弹窗取消、`运行中`、`已归档`、`＋ 新建`（`开始回测` 正确禁用） | 列表与接口契约通过（API 10/10） | 正式站未提交新回测、归档或恢复 |
| 账户 | 先点 `隐藏账户金额` 遮盖真实值，`总览`（`近一月`/`近一周`、`交易记录`）、`持仓`、`委托`（`委托状态`/`策略归属` 弹窗、`应用筛选`/`重置`）、`成交`（`查看策略侧成交` 弹窗取消）；来源标签 `本地仿真` 与 `上次账户快照 · 未更新` 正常 | 列表与接口契约通过 | 未在正式站输出任何真实资金/持仓/成交数字 |
| 设置 · 系统管理 | `系统状态`、`服务管理与启停`（单项 `停止` 弹窗取消）、`上游网关连接`（`探测连接` 与 3 角色状态）、`行情采集与补数`、`WT 策略服务`、`市场观察配置`、`配置文件`（导出/导入/自启控件）、`日志与诊断`（点击 `观衡 Web` 日志、`下载诊断包 (ZIP)` 按钮）、`默认首页` 弹窗取消、`登录与安全` | `停止基础服务` 排空核对 + `恢复任务准入` 取消、`保存自启设置`（CSRF 写入）、`退出全部设备`、配置版本冲突 400 / 导出导入往返（API） | 正式站未执行启停服务、配置保存、补数、探测/接入/轮换证书、改密或全端退出 |

### 0.3.2-debug 最终独立验收复核与回归记录（2026-12-24）

- **交付安装包**：`/Users/lingjiu/code/trade/wondertrader-android-parity/dist/guanheng-native-0.3.2-debug.apk`（`2.9 MB`）
  - 应用 ID：`io.guanheng.mobile.debug`（同包名、同 Debug 签名，实测从 `0.3.1-debug (4)` 原地覆盖升级至 `0.3.2-debug (5)` 成功）
  - 版本：`0.3.2-debug`（`versionCode=5`），`minSdk=28`，`targetSdk=36`，`compileSdk=37`
  - 签名：Android Debug（APK Signature Scheme v2 = `true`，证书 DN `C=US, O=Android, CN=Android Debug`，证书 SHA-256 `85ac8f55434371b5b23ec32ece79b9b762cb4653e0f09837f69942f380f3b89f`）
  - APK SHA-256：`c50ec0ee5225659c292672d529992320e37b8b0f9365335b185f7ae397a68f29`
- **相对 `0.3.1-debug` 独立终审修复项（7 项缺陷 + 6 项加固）**：
  1. `NativeStrategyControlView` / `ParityLogic.validExecutionMode`：修复 `deployment_target.execution_mode` 为 JSON `null` 时向 `/v1/ui/strategy-control` 发送 `"expected_execution_mode": "null"` 触发 HTTP 422 的问题，并防止 `account_environment` / `binding_id` 显示 `"null"`。
  2. `NativeMarketScreen`：市场观察目录按后端真实 `boards[]`（`id -> label`）与 `datasets[].board` 渲染筛选标签（原读不存在的 `group`/`category`）。
  3. `NativeAccountData` / `NativeAccountScreen`：支持读取 `AccountOverviewV4` 顶层 `publication.state`，并对 `source` 空值做保护。
  4. `NativeStrategyScreen`：`loadPerformance` 使用 `message(item, "strategy_version", "")`，避免对未发布版本策略发出 `strategy_version=null` 请求。
  5. `NativeActivity`：`serverForm()` 关闭旧 `api` 并清理 `loginPending`/`restoringSession` 状态；`expired`/`verifySession`/`logout`/`logoutAll`/`changePassword` 全部防护 `api.origin` NPE，并在 `verifySession` 网络异常页补充 `更换服务器`。
  6. `NativeStrategyControlView`：组合编辑器切换模板策略时清空旧成员、任何弹窗重绘前快照未保存的定时/守护字段、修复 `initial_cash` 默认值为空时填入 `"null"`；补充 `pollOperation` 网络错误暂停自动轮询与 `group_id` 校验、`launchDefaultsLoaded` 标志避免清空基准后被回填。
  7. `NativeSettingsScreen`：上游连接 `active_trade_route` 空值保护；两阶段停服弹窗对象数组格式化为摘要（不再直接倾倒原始 JSON）；排空期间及 `stopping` 状态禁用对应服务启停按钮（保留 `wt_monitor` 恢复启动）。
  8. `NativeBacktestScreen` & `NativeMarketScreen`：回测 `shelfMove` 增加 32 位 hex 校验、动态参数 `JSONObject.NULL` 保护、自选重排保存失败时清除旧缓存防复用过期 `version`。
- **自动化检查与模拟器实测（`Medium_Phone`, Android 36, 双隔离本地服务 `19120`/`19121`）**：
  - `:origin:test` **12/12** 通过；`lintDebug` **0 errors, 31 warnings**；`dexdump` 核验全部 5 个 `.dex` 无 `minSdk=28` 不兼容调用（D8 自动 backport）。
  - 8/8 端到端模拟器验收全部通过：原地覆盖升级 `0.3.1(4) → 0.3.2(5)`、五栏及策略子页零 `"null"`/零崩溃、Home 切后台再恢复、冷启动 Keystore 恢复与 CSRF 写入（`停止基础服务` 排空核对/取消 + `保存自启设置` 版本 `2 → 3`）、服务端 `logout-all`/401 失效清槽、双服务器（`19120` → `19121`）来源隔离与切服清旧槽、本地改密并验证旧密 401/新密 200、显式退出清槽。
  - 正式 HTTPS（`https://gh.ling9.cc`）沿用 `0.3.1-debug` 已完成的脱敏只读验收证据；本次未重用已清理的正式凭据、未访问正式站点。
- **未覆盖项（诚实声明）**：
  - 未在真机（Android 9–12 / 实体 HTTPS 网络切换）上执行实测；
  - 未连接真实 QMT 柜台与在线 `WtMonSvr`，策略实盘/仿真启动预览与实际启停、回测任务真实运行与归档/恢复、区间补数完整进度、上游证书激活与系统文件选择器落盘（导入/导出/诊断 ZIP）均待对应隔离联调环境验收；
  - 单策略自动建组、CTA 联合回测、跨模式参数复用在 Web 端仍属拟议能力，不在本次范围。
