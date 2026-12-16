# 观衡 Android

这是观衡首版 Android 工程。应用通过同源 WebView 使用服务端提供的 React 观衡页面和 API。首次打开要填写服务器地址，再用观衡账号登录。

已实现服务器地址设置、Android 返回、重新加载、系统文件选择、配置及诊断导出、市场观察导出和切换服务器后的本机会话清理。业务功能和界面来自服务端同期构建。正式版仅接受可信的 HTTPS 地址。Debug 版额外支持用 `adb reverse` 连接明确指定端口的 `127.0.0.1` HTTP 测试实例。

WebView 按协议、主机和端口核对可信来源。应用拒绝证书异常和跨来源自动跳转，文件选择和下载只对已核验的观衡页面开放。参见 [Android 的 WebView 网址校验指南](https://developer.android.com/privacy-and-security/risks/unsafe-uri-loading)。

## 构建与安装

在 Android Studio 打开 `apps/guanheng/android`，使用 Android SDK Platform 37.0、Build Tools 36.0.0 和 IDE 自带的 JDK。项目使用 Gradle Wrapper 固定构建工具版本。应用支持 Android 9（API 28）及以上，当前以 Android 16（API 36）为目标。

也可以在 Mac 的工程根目录执行以下命令。根据本机安装位置修改 Android Studio 和 SDK 路径。

```sh
export JAVA_HOME="/Applications/Android Studio.app/Contents/jbr/Contents/Home"
export ANDROID_HOME="$HOME/Library/Android/sdk"
./apps/guanheng/android/gradlew -p apps/guanheng/android assembleDebug testDebugUnitTest lintDebug
"$ANDROID_HOME/platform-tools/adb" devices
"$ANDROID_HOME/platform-tools/adb" -s emulator-5554 install -r apps/guanheng/android/app/build/outputs/apk/debug/app-debug.apk
```

将 `emulator-5554` 换成当前设备编号。调试包的应用 ID 是 `io.guanheng.android.debug`，正式包使用 `io.guanheng.android`。正式对外分发需要独立签名。

## 模拟器本地验收

从工程根目录启动一个临时观衡实例。需要 Node 和工程现有的 Python 开发环境。命令使用 `uv` 安装锁定的 Python 依赖，也可用已安装相同依赖的 Python 执行 `dev_server.py`。

```sh
npm --prefix apps/guanheng/console ci
npm --prefix apps/guanheng/console run build
uv run --project apps/guanheng --locked --extra qmt-market python -B apps/guanheng/android/dev_server.py --port 19120
```

终端会要求为 `android-fixture` 设置本次测试的临时密码。模拟服务使用独立临时目录和回环端口。保持终端运行，在另一终端执行以下命令。

```sh
"$ANDROID_HOME/platform-tools/adb" -s emulator-5554 reverse tcp:19120 tcp:19120
"$ANDROID_HOME/platform-tools/adb" -s emulator-5554 shell am start -n io.guanheng.android.debug/io.guanheng.android.MainActivity
```

在应用里填 `http://127.0.0.1:19120`，使用 `android-fixture` 登录。测试切换服务器时，可以在另一个终端启动第二个端口，例如 19121，同时增加对应的反向映射。正式数据源、远程 HTTPS 部署和各手机品牌系统的差异单独验收。
