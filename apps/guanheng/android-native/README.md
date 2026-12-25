# 观衡原生 Android

此目录是观衡原生 Android 工程。行情、策略、回测、账户和设置使用 Android 控件，调用观衡 Web 已有的登录与业务 API。应用 ID 为 `io.guanheng.mobile`，Debug 包为 `io.guanheng.mobile.debug`。

## 分阶段开发

| 阶段 | 功能和验收范围 |
| --- | --- |
| 行情 | 自选首屏展示指数、分时缩略图、价格和涨跌。原生详情支持分时、分钟、日周 K、均线和成交量。图内支持双指或双击缩放、横向拖动和长按查看价位 |
| 策略 | 运行与控制（组选择、组合新建/编辑/删除、成员参数、定时启停与异常守护、启动预览与实盘风险确认、停止/强停、操作编号恢复）、运行日志、WT 监控面板、目标记录（游标分页/409 重载）、策略成交、分账预览、过滤器操作及策略库/线上表现 |
| 回测 | 记录（正式报告目录，支持归档）、运行中（含最近已结束任务与 `archived` 状态跳转）、已归档（独立归档管理，支持恢复）。新建表单、进度取消、报告对比及参数复跑 |
| 账户 | 总览、持仓、委托和成交。支持账户上下文来源标签、发布与过期/待核实状态、金额遮盖、证券/状态/策略归属筛选、策略侧成交入口及从持仓/委托/成交详情跳转行情 |
| 设置 | 运行状态、基础服务单项及批量启停（两阶段排空核对）、上游连接探测/同机接入/跨机 CSR 激活、行情采集配置/归档进度回执/区间补数、WT 策略服务配置、市场观察配置、配置导出与系统文件选择器导入（含 120 KiB 上限与版本冲突重载）、日志与诊断包 ZIP 下载、默认首页、修改密码、退出当前设备与退出全部设备 |
| 真机 | 本机模拟流程通过后，再接入正式服务器和 HTTPS |

## 本机模拟器验收

在 `Medium_Phone`（Android 16）安装原生 Debug 包，并通过 `adb reverse` 调用本机隔离的观衡服务，使用模拟行情和回测数据。

| 页面 | 实测 |
| --- | --- |
| 五栏导航 | 在模拟器依次切换行情、策略、回测、账户和设置，核对导航选中状态 |
| 行情 | 实测指数摘要、证券搜索、自选添加后的读回、日 K、5 分钟线、分时和双指缩放。自选编辑联调使用隔离样例存储，正式环境的 Windows 文件锁单独验收 |
| 策略 | 用隔离样例查看策略首页、线上净值和目标仓位详情 |
| 回测 | 用隔离的 ETF 样例运行器实测编辑滑点、提交、打开匹配的报告、读取逐日资金与成交，以及把原区间和滑点带入下一次表单 |
| 账户 | 用隔离样例验收总览和遮盖金额、持仓详情、打开行情并返回、委托和成交 |
| 设置 | 模拟器修改默认首页，保存市场观察自启配置，重新进入服务管理核对已保存状态 |

## 构建并联调

在工程根目录使用已有 Android Studio JDK、SDK 和已提交的 Gradle Wrapper。

```sh
export JAVA_HOME="/Applications/Android Studio.app/Contents/jbr/Contents/Home"
export ANDROID_HOME="$HOME/Library/Android/sdk"
./apps/guanheng/android-native/gradlew -p apps/guanheng/android-native assembleDebug lintDebug :origin:test
"$ANDROID_HOME/platform-tools/adb" -s emulator-5554 install -r apps/guanheng/android-native/app/build/outputs/apk/debug/app-debug.apk
```

在工程根目录启动本机隔离观衡服务，按提示为 `android-fixture` 设置临时测试密码。

```sh
npm --prefix apps/guanheng/console ci
npm --prefix apps/guanheng/console run build
uv run --project apps/guanheng --locked --extra qmt-market python -B apps/guanheng/android-native/dev_server.py --port 19120
```

保持该终端运行，在另一个终端执行端口映射。将 `emulator-5554` 改成实际设备编号。

```sh
"$ANDROID_HOME/platform-tools/adb" -s emulator-5554 reverse tcp:19120 tcp:19120
```

打开原生 App，填写 `http://127.0.0.1:19120`，用 `android-fixture` 登录。模拟样例和正式数据分别验收。

原生版通过 Android Keystore（AES-256-GCM + `ServerOrigin` AAD）加密保存服务端签发的不透明 `guanheng_user` 会话令牌，并记住上次登录用户名；用户保持勾选「记住密码」时，登录凭据会单独加密保存在与来源绑定的 Keystore 槽位中，不写入日志。冷启动与强停重启后先向服务端调用 `/v1/auth/session` 核验并获取最新 `csrf` 令牌；若会话已过期（或服务端重启），则自动使用已保存凭据静默续登，失败（401/403/429）时清除凭据并回到登录页。显式退出、退出全部设备、修改密码或切换服务器后均清除本地会话与已保存凭据。登录表单同时提供系统自动填充提示并在登录成功时提交 Autofill。请求仍只发送给选定来源，禁止自动跟随重定向；HTTPS 连接遵循 Android 系统代理设置并校验证书，Debug 的 HTTP 例外仅限明确端口的 `127.0.0.1`。

受管服务器使用登录会话、同源校验和 CSRF 校验受理回测提交及取消。提交前，App 持久化本次编号与请求内容；遇到超时、切页或重启时，会先核对原编号。服务端暂未查到任务时，可以用原编号重试。

行情快照按服务器返回的时效标记过期。账户资产走势从服务端已经收到的真实资金观察积累，每 15 分钟保留该窗口的最近一笔，并按已核实的账户来源隔离。初次部署没有历史时，页面会显示待积累状态。
