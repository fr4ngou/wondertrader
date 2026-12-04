#pragma once

#include "../../Includes/IDataReader.h"
#include "../../Includes/WTSStruct.h"
#include "../../Includes/WTSVariant.hpp"
#include <memory>
#include <stdexcept>
#include <string>

namespace guanheng::qmt
{
// 两种 Porter 都在调用线程上同步交付一批数据。后端只拥有线程安全的 gRPC stub。
class PorterHistory
{
public:
    using ReadTicks = void (*)(void*, wtp::WTSTickStruct*, uint32_t);
    virtual ~PorterHistory() = default;
    virtual bool bars(void*, const char*, wtp::WTSKlinePeriod, wtp::FuncReadBars, bool final) = 0;
    virtual bool factors(void*, const char*, wtp::FuncReadFactors) = 0;
    // 失败返回 false。成功的空页返回 true，保持调用者的 Tick 缓存为空。
    virtual bool ticks(void*, const char*, uint32_t, ReadTicks) = 0;
    virtual bool covers(uint64_t start, uint64_t end) const = 0;
    using Log = void(*)(const char*);
#ifdef QMT_WITH_GRPC
    static std::shared_ptr<PorterHistory> connect(wtp::WTSVariant*, Log);
#endif
};

// 原 DLL 也识别显式选择。缺少 gRPC 构建时拒绝启动该实例。
struct HistoryRouting
{
    std::shared_ptr<PorterHistory> backend;    // 存活到 Reader 或回放线程退出。
    bool rejected = false;                    // 此配置失败后阻止原生 run 进入引擎。
    bool configure(wtp::WTSVariant* parent, bool external, PorterHistory::Log log)
    {
        rejected = false;
        backend.reset();
        auto cfg = parent ? parent->get("history_loader") : nullptr;
        if (!cfg || cfg->getString("source") == "native")
            return true;
        try
        {
            if (cfg->getString("source") != "qmt_proxy")
                throw std::invalid_argument("Unknown history_loader.source");
            if (external)
                throw std::invalid_argument("QMT and Python history loaders conflict");
#ifdef QMT_WITH_GRPC
            backend = PorterHistory::connect(cfg, log);
            return true;
#else
            throw std::invalid_argument("Porter built without QMT Proxy support");
#endif
        }
        catch (const std::exception& error)
        {
            log(error.what());
            rejected = true;
            return false;
        }
    }
};
}
