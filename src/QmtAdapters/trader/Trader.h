#pragma once

#include "../common/AdapterTypes.h"

#include "../../Includes/ITraderApi.h"
#include "../../Includes/WTSTradeDef.hpp"
#include "../../Includes/WTSCollection.hpp"

#include <cstdint>
#include <optional>
#include <thread>
#include <variant>

namespace guanheng::qmt
{

using TradeEvent = std::variant<std::monostate, WtRef<wtp::WTSOrderInfo>, WtRef<wtp::WTSTradeInfo>>;

enum class Query { Account, Positions, Orders, Trades };

// 后端方法由适配器属主串行调用。后端拥有资源、超时和缓冲；任何方法均不直接回调 WT。
class TradeBackend
{
public:
    virtual ~TradeBackend() = default;
    virtual bool connect() = 0;
    // 关闭当前会话，停止派送该会话的回报。原委托与成交事实仍由后端保留供查询。
    virtual void disconnect() noexcept = 0;
    // 成功返回 YYYYMMDD 交易日。账户认证和权限由后端拥有。
    virtual std::optional<std::uint32_t> login(const char* user, const char* pass, const char* product) = 0;
    // 成功注销后不得再派送该登录的旧回报；失败时适配器关闭连接。
    virtual bool logout() = 0;
    virtual bool makeEntrustID(char* buffer, int size) = 0;
    // 空数组表示成功且无记录；空指针表示查询失败。数组所有权转给调用方。
    virtual WtRef<wtp::WTSArray> query(Query kind) = 0;
    // 0 表示本次提交受理，负值表示失败。传入对象只在调用期间有效，后台若保留须复制。
    virtual int insert(const wtp::WTSEntrust& order) = 0;
    virtual int cancel(const wtp::WTSEntrustAction& order) = 0;
    // 回报对象所有权转给调用方。消息按源顺序，每次返回至多一条。
    virtual ReadStatus next(TradeEvent& event) = 0;
};

class Trader final : public wtp::ITraderApi
{
public:
    Trader() = default;
    // 只在属主线程绑定一次，宿主默认只授权查询。
    bool bind(TradeBackend* backend, bool writesEnabled = false) noexcept;
    bool onOwner() const noexcept;
    // 宿主在构造线程调用 release 或析构；后端必须晚于适配器析构。
    ~Trader() override;
    Trader(const Trader&) = delete;
    Trader& operator=(const Trader&) = delete;
    bool init(wtp::WTSVariant*) override;
    void release() override;
    void registerSpi(wtp::ITraderSpi* spi) override;
    void connect() override;
    void disconnect() override;
    bool isConnected() override;
    int login(const char* user, const char* pass, const char* product) override;
    int logout() override;
    bool makeEntrustID(char* buffer, int size) override;
    int queryAccount() override;
    int queryPositions() override;
    int queryOrders() override;
    int queryTrades() override;
    int querySettlement(std::uint32_t) override;
    int orderInsert(wtp::WTSEntrust* order) override;
    int orderAction(wtp::WTSEntrustAction* order) override;
    // 宿主在属主线程推进；查询快照和推送分别走 WT 的回调。
    ReadStatus pump();

private:
    bool ready() const;
    int query(Query kind);
    TradeBackend* backend_ = nullptr;              // 宿主持有，绑定到析构期间有效。
    const std::thread::id owner_ = std::this_thread::get_id(); // 交易推进及 WT 回调的唯一属主。
    bool writesEnabled_ = false;                   // 随后端绑定一次，默认只读。
    wtp::ITraderSpi* spi_ = nullptr;               // WT 借用的回调对象，存活到 release。
    bool connected_ = false;                       // 底层会话是否打开。
    bool loggedIn_ = false;                        // 当前会话是否已完成账户认证。
};

// 与 WT 工厂配合的属主线程扩展。绑定不转移后端所有权，推进一次至多消费一条记录。
using BindTraderBackend = bool (*)(wtp::ITraderApi*, TradeBackend*, bool) noexcept;
using PumpTrader = ReadStatus (*)(wtp::ITraderApi*);

}
