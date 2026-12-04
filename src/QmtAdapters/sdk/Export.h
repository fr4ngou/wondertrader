#pragma once

// 生成消息的静态默认实例、描述符和服务代码由唯一 SDK DLL 导出。
#if defined(_WIN32) && defined(QMT_PROXY_SDK_BUILD)
#define QMT_SDK_API __declspec(dllexport)
#elif defined(_WIN32)
#define QMT_SDK_API __declspec(dllimport)
#else
#define QMT_SDK_API
#endif
