# 观衡原生 Android

此目录是独立的原生 Android 工程。行情、策略、回测、账户和设置使用 Android 控件，调用观衡 Web 已有的登录与业务 API。[Android WebView 版](../android/README.md)留在原目录，两个 Debug 包可以同时安装。

| 版本 | 调试应用 ID | 当前内容 |
| --- | --- | --- |
| Android Web | `io.guanheng.android.debug` | 现有观衡 Web 与 Android 的文件选择、服务器切换 |
| Android 原生 | `io.guanheng.mobile.debug` | 原生登录、五栏导航及行情、策略、回测、账户、设置 |

## 分阶段开发

| 阶段 | 功能和验收范围 |
| --- | --- |
| 行情 | 自选首屏展示指数、分时缩略图、价格和涨跌。原生详情支持分时、分钟、日周 K、均线和成交量。图内支持双指或双击缩放、横向拖动和长按查看价位 |
| 策略 | 我的策略、策略库和运行记录。按服务端身份读取净值、目标仓位和运行持仓。策略组编辑及启停预览待接入 |
| 回测 | 记录、运行中和归档入口。新建表单按清单编辑日期、标的、滑点、参数。按任务编号核对报告，读取逐日资金与成交页。兼容的归档参数可带入下一次回测 |
| 账户 | 总览、持仓、委托和成交。支持金额遮盖、持仓排序、由持仓详情打开行情并返回。资产分布只使用同一账户范围、同一交易日的有效观察 |
| 设置 | 系统状态、服务自启、上游状态、配置导出、归档回执、日志、默认首页及登录安全。配置导入和服务启停待接入 |
| 真机 | 本机模拟流程通过后，再接入正式服务器和 HTTPS |

## 本机模拟器验收

在 `Medium_Phone`（Android 16）同时安装两个 Debug 包。原生版通过 `adb reverse` 调用本机隔离的观衡服务，使用模拟行情和回测数据。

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
./apps/guanheng/android/gradlew -p apps/guanheng/android-native assembleDebug lintDebug :origin:test
"$ANDROID_HOME/platform-tools/adb" -s emulator-5554 install -r apps/guanheng/android-native/app/build/outputs/apk/debug/app-debug.apk
```

复用 [Android Web 版的本机观衡模拟服务](../android/README.md#模拟器本地验收) 和相同的 `adb reverse` 映射。把 `emulator-5554` 改成实际设备编号。打开原生版，填写 `http://127.0.0.1:19120` 后用模拟账号登录。模拟样例和正式数据需分别验收。

原生版的登录会话留在当前进程，重新启动 App 后重新登录。请求只发送给选定来源，客户端禁止自动跟随重定向。更换服务器会清空本机会话和当前页面。HTTPS 连接遵循 Android 系统代理设置并校验证书。Debug 的 HTTP 例外限明确端口的 `127.0.0.1`，直接连接模拟服务。

受管服务器使用登录会话、同源校验和 CSRF 校验受理回测提交及取消。提交前，App 持久化本次编号与请求内容；遇到超时、切页或重启时，会先核对原编号。服务端暂未查到任务时，可以用原编号重试。

行情快照按服务器返回的时效标记过期。账户资产走势从服务端已经收到的真实资金观察积累，每 15 分钟保留该窗口的最近一笔，并按已核实的账户来源隔离。初次部署没有历史时，页面会显示待积累状态。
