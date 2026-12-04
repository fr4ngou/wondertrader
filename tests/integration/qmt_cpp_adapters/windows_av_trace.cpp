// 仅供 Windows x64 诊断。让 ctypes 收到原异常，同时在 stderr 保留原生模块和偏移。
#include <windows.h>
#include <cstdio>
#include <cstring>

namespace {
LONG CALLBACK traceAccessViolation(EXCEPTION_POINTERS* fault)
{
    if (fault->ExceptionRecord->ExceptionCode != EXCEPTION_ACCESS_VIOLATION)
        return EXCEPTION_CONTINUE_SEARCH;
    thread_local bool tracing = false;
    if (tracing)
        return EXCEPTION_CONTINUE_SEARCH;
    tracing = true;
    CONTEXT frame = *fault->ContextRecord;
    HANDLE output = GetStdHandle(STD_ERROR_HANDLE);
    for (unsigned depth = 0; frame.Rip && depth < 32; ++depth)
    {
        MEMORY_BASIC_INFORMATION memory{};
        char module[MAX_PATH]{};
        if (!VirtualQuery(reinterpret_cast<void*>(frame.Rip), &memory, sizeof(memory)) ||
            memory.Type != MEM_IMAGE ||
            !GetModuleFileNameA(static_cast<HMODULE>(memory.AllocationBase), module, sizeof(module)))
            break;
        const char* name = std::strrchr(module, '\\');
        char line[MAX_PATH + 96]{};
        const int size = std::snprintf(line, sizeof(line), "native AV thread %lu frame %u %s+0x%llx\r\n",
            GetCurrentThreadId(), depth, name ? name + 1 : module,
            static_cast<unsigned long long>(frame.Rip - reinterpret_cast<DWORD64>(memory.AllocationBase)));
        DWORD written = 0;
        if (size > 0 && size < sizeof(line))
            WriteFile(output, line, static_cast<DWORD>(size), &written, nullptr);

        DWORD64 imageBase = 0;
        PRUNTIME_FUNCTION function = RtlLookupFunctionEntry(frame.Rip, &imageBase, nullptr);
        const DWORD64 previousStack = frame.Rsp;
        if (function)
        {
            PVOID handlerData = nullptr;
            DWORD64 establisherFrame = 0;
            RtlVirtualUnwind(UNW_FLAG_NHANDLER, imageBase, frame.Rip, function, &frame,
                             &handlerData, &establisherFrame, nullptr);
        }
        else
        {
            // 无 unwind 元数据的 x64 叶函数没有栈帧，返回地址在 RSP。
            SIZE_T bytes = 0;
            if (!ReadProcessMemory(GetCurrentProcess(), reinterpret_cast<void*>(frame.Rsp),
                                   &frame.Rip, sizeof(frame.Rip), &bytes) || bytes != sizeof(frame.Rip))
                break;
            frame.Rsp += sizeof(frame.Rip);
        }
        if (frame.Rsp <= previousStack)
            break;
    }
    tracing = false;
    return EXCEPTION_CONTINUE_SEARCH;
}
}

extern "C" __declspec(dllexport) BOOL install_av_trace()
{
    return AddVectoredExceptionHandler(1, traceAccessViolation) != nullptr;
}
