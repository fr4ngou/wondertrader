#include "Trader.h"

#include <cassert>

namespace guanheng::qmt
{
Trader::~Trader()
{
    assert(onOwner());
    if (connected_)
        backend_->disconnect();
}

bool Trader::onOwner() const noexcept { return owner_ == std::this_thread::get_id(); }

bool Trader::bind(TradeBackend* backend, bool writesEnabled) noexcept
{
    if (!onOwner() || backend_ || !backend)
        return false;
    backend_ = backend;
    writesEnabled_ = writesEnabled;
    return true;
}

bool Trader::init(wtp::WTSVariant*) { return onOwner() && backend_; }

void Trader::registerSpi(wtp::ITraderSpi* spi)
{
    if (onOwner())
        spi_ = spi;
}

void Trader::connect()
{
    if (!onOwner() || !backend_ || !spi_ || connected_)
        return;
    connected_ = backend_->connect();
    spi_->handleEvent(wtp::WTE_Connect, connected_ ? 0 : -1);
}

void Trader::disconnect()
{
    if (!onOwner() || !connected_)
        return;
    connected_ = false;
    loggedIn_ = false;
    backend_->disconnect();
    if (spi_)
        spi_->handleEvent(wtp::WTE_Close, 0);
}

void Trader::release()
{
    if (!onOwner())
        return;
    spi_ = nullptr;
    disconnect();
}

bool Trader::isConnected() { return onOwner() && connected_; }

int Trader::login(const char* user, const char* pass, const char* product)
{
    if (!isConnected() || !spi_ || loggedIn_)
        return -1;
    const auto date = backend_->login(user, pass, product);
    loggedIn_ = date.value_or(0) != 0;
    const auto admitted = loggedIn_;
    // WT 收到登录成功后可立即发查询，先发布本地会话状态。
    spi_->onLoginResult(admitted, admitted ? "" : "QMT backend login failed", admitted ? *date : 0);
    return admitted ? 0 : -1;
}

bool Trader::ready() const { return onOwner() && connected_ && loggedIn_ && spi_; }

int Trader::logout()
{
    if (!ready())
        return -1;
    loggedIn_ = false;
    if (!backend_->logout())
    {
        disconnect();
        return -1;
    }
    spi_->onLogout();
    return 0;
}

bool Trader::makeEntrustID(char* buffer, int size)
{
    return ready() && writesEnabled_ && buffer && size > 0 && backend_->makeEntrustID(buffer, size);
}

int Trader::query(Query kind)
{
    if (!ready())
        return -1;
    auto rows = backend_->query(kind);
    if (!rows)
        return -1;
    switch (kind)
    {
    case Query::Account: spi_->onRspAccount(rows.get()); break;
    case Query::Positions: spi_->onRspPosition(rows.get()); break;
    case Query::Orders: spi_->onRspOrders(rows.get()); break;
    case Query::Trades: spi_->onRspTrades(rows.get()); break;
    }
    return 0;
}

int Trader::queryAccount() { return query(Query::Account); }
int Trader::queryPositions() { return query(Query::Positions); }
int Trader::queryOrders() { return query(Query::Orders); }
int Trader::queryTrades() { return query(Query::Trades); }
int Trader::querySettlement(std::uint32_t) { return -1; }

int Trader::orderInsert(wtp::WTSEntrust* order)
{
    return ready() && writesEnabled_ && order ? backend_->insert(*order) : -1;
}

int Trader::orderAction(wtp::WTSEntrustAction* order)
{
    return ready() && writesEnabled_ && order && order->getActionFlag() == wtp::WAF_CANCEL ? backend_->cancel(*order) : -1;
}

ReadStatus Trader::pump()
{
    if (!ready())
        return ReadStatus::Disconnected;
    TradeEvent event;
    const auto status = backend_->next(event);
    if (status == ReadStatus::Disconnected)
        disconnect();
    if (status != ReadStatus::Data)
        return status;
    if (auto* order = std::get_if<WtRef<wtp::WTSOrderInfo>>(&event); order && *order)
        spi_->onPushOrder(order->get());
    else if (auto* trade = std::get_if<WtRef<wtp::WTSTradeInfo>>(&event); trade && *trade)
        spi_->onPushTrade(trade->get());
    return status;
}
}

#ifdef QMT_WITH_GRPC
namespace guanheng::qmt { wtp::ITraderApi* createLiveTrader(); }
#endif

extern "C"
{
EXPORT_FLAG wtp::ITraderApi* createTrader()
{
#ifdef QMT_WITH_GRPC
    try { return guanheng::qmt::createLiveTrader(); }
#else
    try { return new guanheng::qmt::Trader(); }
#endif
    catch (...) { return nullptr; }
}

EXPORT_FLAG void deleteTrader(wtp::ITraderApi*& api)
{
#ifdef QMT_WITH_GRPC
    delete api;
    api = nullptr;
#else
    auto* trader = dynamic_cast<guanheng::qmt::Trader*>(api);
    if (trader && trader->onOwner())
    {
        delete trader;
        api = nullptr;
    }
#endif
}

EXPORT_FLAG bool bindQmtTraderBackend(wtp::ITraderApi* api, guanheng::qmt::TradeBackend* backend, bool writesEnabled) noexcept
{
    auto* trader = dynamic_cast<guanheng::qmt::Trader*>(api);
    return trader && trader->bind(backend, writesEnabled);
}

EXPORT_FLAG guanheng::qmt::ReadStatus pumpQmtTrader(wtp::ITraderApi* api)
{
    auto* trader = dynamic_cast<guanheng::qmt::Trader*>(api);
    return trader ? trader->pump() : guanheng::qmt::ReadStatus::Disconnected;
}
}
