#pragma once

// 先读入受 SDK 头文件保护的 GDI 定义，确保后续包含 Windows.h 时
// 不会再次定义 GetObject。RapidJSON 声明和 WT 调用点都使用原方法名。
#include <windows.h>
#include <wingdi.h>
#ifdef GetObject
#undef GetObject
#endif
