#pragma once

#include "../common/AdapterTypes.h"

#include "../../Includes/IParserApi.h"
#include "../../Includes/WTSStruct.h"

#include <thread>

namespace guanheng::qmt
{

// 后端方法由适配器属主串行调用。后端拥有资源、超时和缓冲；任何方法均不直接回调 WT。
class QuoteBackend
{
public:
    virtual ~QuoteBackend() = default;
    virtual bool connect() = 0;
    // 停止当前会话并清除尚未消费的行情，避免重连后交付旧会话行情。
    virtual void disconnect() noexcept = 0;
    virtual ReadStatus next(wtp::WTSTickStruct& tick) = 0;
};

class Parser final : public wtp::IParserApi
{
public:
    Parser() = default;
    // 模块工厂生成的实例在属主线程绑定一次后端，再交给 WT 初始化。
    bool bind(QuoteBackend* backend) noexcept;
    bool onOwner() const noexcept;
    // 宿主在构造线程调用 release 或析构；后端必须晚于适配器析构。
    ~Parser() override;
    Parser(const Parser&) = delete;
    Parser& operator=(const Parser&) = delete;
    bool init(wtp::WTSVariant*) override;
    void release() override;
    bool connect() override;
    bool disconnect() override;
    bool isConnected() override;
    void subscribe(const wtp::CodeSet& codes) override;
    void unsubscribe(const wtp::CodeSet& codes) override;
    void registerSpi(wtp::IParserSpi* spi) override;
    // 宿主在属主线程推进一次；Data 表示消费了底层记录，未订阅记录不会产生回调。
    ReadStatus pump();

private:
    QuoteBackend* backend_ = nullptr;             // 宿主持有，绑定到析构期间有效。
    const std::thread::id owner_ = std::this_thread::get_id(); // 构造线程拥有全部状态与回调。
    wtp::IParserSpi* spi_ = nullptr;              // WT 借用的回调对象，存活到 release。
    wtp::CodeSet subscriptions_;                   // 属主线程持有的交易所.证券代码集合。
    bool connected_ = false;                      // 后端行情会话是否打开。
};

// 与 WT 工厂配合的属主线程扩展。绑定不转移后端所有权，推进一次至多消费一条记录。
using BindParserBackend = bool (*)(wtp::IParserApi*, QuoteBackend*) noexcept;
using PumpParser = ReadStatus (*)(wtp::IParserApi*);

}
