#include "history/HistoryLoader.h"
#include "parser/Parser.h"
#include "trader/Trader.h"
#include "../../../src/Includes/WTSDataDef.hpp"

#include <algorithm>
#include <algorithm>
#include <cstring>
#include <deque>
#include <iostream>
#include <memory>
#include <stdexcept>
#include <string>
#include <thread>
#include <utility>

#ifdef _WIN32
#include <windows.h>
#else
#include <dlfcn.h>
#endif

using namespace guanheng::qmt;
using namespace wtp;

namespace
{
void check(bool condition, const char* reason)
{
    if (!condition)
        throw std::runtime_error(reason);
}

class PluginLibrary
{
public:
    explicit PluginLibrary(const char* path)
    {
#ifdef _WIN32
        handle_ = LoadLibraryA(path);
#else
        handle_ = dlopen(path, RTLD_NOW | RTLD_LOCAL);
#endif
        if (!handle_)
            throw std::runtime_error(std::string("cannot load plugin ") + path);
    }

    ~PluginLibrary()
    {
#ifdef _WIN32
        FreeLibrary(handle_);
#else
        dlclose(handle_);
#endif
    }

    PluginLibrary(const PluginLibrary&) = delete;
    PluginLibrary& operator=(const PluginLibrary&) = delete;

    template<class Function> Function symbol(const char* name) const
    {
#ifdef _WIN32
        const auto address = GetProcAddress(handle_, name);
#else
        const auto address = dlsym(handle_, name);
#endif
        if (!address)
            throw std::runtime_error(std::string("missing plugin export ") + name);
        return reinterpret_cast<Function>(address);
    }

private:
#ifdef _WIN32
    HMODULE handle_; // 测试期间持有动态库，库内对象必须先释放。
#else
    void* handle_;  // 测试期间持有动态库，库内对象必须先释放。
#endif
};

// WT 的删除入口接受指针引用，把实例交回生产它的动态库。
template<class Api>
auto createInstance(Api* (*create)(), void (*destroy)(Api*&))
{
    const auto drop = [destroy](Api* instance) { destroy(instance); };
    std::unique_ptr<Api, decltype(drop)> instance(create(), drop);
    check(bool(instance), "plugin factory did not create an instance");
    return instance;
}

constexpr char stock[] = "510300";
constexpr char stockCode[] = "SSE.STK.510300";
constexpr std::uint32_t tradingDate = 20261029;

class Quotes final : public QuoteBackend
{
public:
    ReadStatus status = ReadStatus::Data; // 下一次推进返回的替身来源状态。
    int closed = 0;                      // 后端断开次数，用于核查释放与重连。
    bool connect() override { return true; }
    void disconnect() noexcept override { ++closed; }

    ReadStatus next(WTSTickStruct& tick) override
    {
        wt_strcpy(tick.exchg, "SSE");
        wt_strcpy(tick.code, stock);
        tick.price = 4.25;
        tick.total_volume = 100;
        tick.action_date = tradingDate;
        tick.action_time = 93000000;
        tick.trading_date = tradingDate;
        return status;
    }
};

class ParserSink final : public IParserSpi
{
public:
    int quotes = 0;    // WT 接收的真实结构回调次数。
    int closed = 0;    // WT 接收的断开通知次数。
    void handleSymbolList(const WTSArray*) override {}
    void handleParserLog(WTSLogLevel, const char*) override {}
    IBaseDataMgr* getBaseDataMgr() override { return nullptr; }

    void handleEvent(WTSParserEvent event, int32_t result) override
    {
        check(result == 0, "parser event failure");
        if (event == WPE_Close)
            ++closed;
    }

    void handleQuote(WTSTickData* tick, uint32_t flag) override
    {
        check(flag == 1 && std::string_view(tick->code()) == stock && tick->price() == 4.25, "quote mapping");
        ++quotes;
    }
};

class History final : public HistoryBackend
{
public:
    bool unordered = false; // 模拟后端异常返回逆序时间。

    std::vector<WTSBarStruct> bars(std::string_view code, WTSKlinePeriod period, BarKind kind) override
    {
        if (code != stockCode)
            return {};
        WTSBarStruct first;
        first.date = tradingDate;
        first.time = 3610290931ULL;
        first.close = kind == BarKind::Raw ? 4.25 : 4.45;
        auto second = first;
        second.time += 1;
        if (period == KP_DAY)
            second.date += 1;
        return unordered ? std::vector<WTSBarStruct>{second, first} : std::vector<WTSBarStruct>{first, second};
    }

    std::vector<FactorSeries> factors(std::string_view code) override
    {
        if (!code.empty() && code != stockCode)
            return {};
        return {{stockCode, {20261028, tradingDate}, {1.0, 1.1}}};
    }
};

void copyHistoryBars(void* output, WTSBarStruct* values, uint32_t count)
{
    static_cast<std::vector<WTSBarStruct>*>(output)->assign(values, values + count);
}

class HistoryReader final : public IDataReader
{
public:
    void onMinuteEnd(uint32_t, uint32_t, uint32_t) override {}
    WTSTickSlice* readTickSlice(const char*, uint32_t, uint64_t) override { return nullptr; }

    WTSKlineSlice* readKlineSlice(const char* code, WTSKlinePeriod period, uint32_t count, uint64_t) override
    {
        if (!_loader || !count || !_loader->loadFinalHisBars(&rows_, code, period, copyHistoryBars))
            return nullptr;
        const auto length = std::min<std::size_t>(rows_.size(), count);
        return WTSKlineSlice::create(code, period, 1, rows_.data() + rows_.size() - length, static_cast<int32_t>(length));
    }

private:
    std::vector<WTSBarStruct> rows_; // 读者持有缓存，切片借用至下一次读入。
};

class Trading final : public TradeBackend
{
public:
    int inserts = 0;                       // 模拟提交次数，拒绝路径不得改变。
    int cancels = 0;                       // 模拟撤单次数，拒绝路径不得改变。
    int closed = 0;                        // 模拟会话关闭次数。
    bool online = true;                    // 测试控制后端连接是否仍有效。
    bool queryFails = false;               // 模拟查询失败，区分空快照。
    bool logoutFails = false;              // 模拟无法确认注销。
    bool loginFails = false;               // 模拟不可用账户。
    std::deque<TradeEvent> pending;        // 替身送给 WT 的后续回报，持有对象到取出。

    bool connect() override { return online; }

    void disconnect() noexcept override
    {
        pending.clear();
        ++closed;
    }
    std::optional<std::uint32_t> login(const char*, const char*, const char*) override
    {
        if (loginFails)
            return std::nullopt;
        return tradingDate;
    }
    bool logout() override
    {
        if (logoutFails)
            return false;
        pending.clear();
        return true;
    }
    bool makeEntrustID(char* buffer, int size) override
    {
        constexpr char id[] = "offline-001";
        if (size < static_cast<int>(sizeof(id)))
            return false;
        std::memcpy(buffer, id, sizeof(id));
        return true;
    }

    WtRef<WTSArray> query(Query kind) override
    {
        if (queryFails)
            return {};
        WtRef<WTSArray> rows(WTSArray::create());
        if (kind == Query::Account)
        {
            WtRef<WTSAccountInfo> account(WTSAccountInfo::create());
            account->setBalance(10000);
            rows->append(account.get());
        }
        return rows;
    }

    int insert(const WTSEntrust& order) override
    {
        check(std::string_view(order.getEntrustID()) == "offline-001", "original entrust identity");
        ++inserts;
        WtRef<WTSOrderInfo> accepted(WTSOrderInfo::create());
        accepted->setOrderID("offline-order-001");
        accepted->setEntrustID(order.getEntrustID());
        pending.emplace_back(std::move(accepted));
        return 0;
    }

    int cancel(const WTSEntrustAction& order) override
    {
        check(std::string_view(order.getOrderID()) == "offline-order-001", "original cancel identity");
        ++cancels;
        WtRef<WTSOrderInfo> cancelled(WTSOrderInfo::create());
        cancelled->setOrderID(order.getOrderID());
        cancelled->setOrderState(WOS_Canceled);
        pending.emplace_back(std::move(cancelled));
        return 0;
    }

    ReadStatus next(TradeEvent& event) override
    {
        if (!online)
            return ReadStatus::Disconnected;
        if (pending.empty())
            return ReadStatus::Empty;
        event = std::move(pending.front());
        pending.pop_front();
        return ReadStatus::Data;
    }
};

class TraderSink final : public ITraderSpi
{
public:
    explicit TraderSink(ITraderApi& api) : api(api) {}
    ITraderApi& api;      // WT 接口，测试登录和查询从回调里重入。
    int accounts = 0;     // 成功返回的资金快照次数。
    int queries = 0;      // 成功返回的持仓、委托和成交快照次数。
    int orders = 0;       // 委托和撤单回报次数。
    int trades = 0;       // 独立成交回报次数。
    int closed = 0;       // 当前会话断开回调次数。
    bool logged = false;  // 最近一次登录回报的结果。

    IBaseDataMgr* getBaseDataMgr() override { return nullptr; }

    void handleEvent(WTSTraderEvent event, int32_t result) override
    {
        if (event == WTE_Connect && result == 0)
            api.login("offline", "", "");
        if (event == WTE_Close)
            ++closed;
    }

    void onLoginResult(bool success, const char*, std::uint32_t date) override
    {
        logged = success;
        if (success)
        {
            check(date == tradingDate, "trading day");
            check(api.queryPositions() == 0, "reentrant positions query");
        }
    }

    void onRspAccount(WTSArray* rows) override
    {
        check(rows && rows->size() == 1, "account row");
        auto* account = static_cast<WTSAccountInfo*>(rows->at(0));
        check(account->getBalance() == 10000, "account balance");
        ++accounts;
    }

    void onRspPosition(const WTSArray* rows) override { empty(rows); }
    void onRspOrders(const WTSArray* rows) override { empty(rows); }
    void onRspTrades(const WTSArray* rows) override { empty(rows); }

    void onPushOrder(WTSOrderInfo* order) override
    {
        check(std::string_view(order->getOrderID()) == "offline-order-001", "order callback identity");
        ++orders;
    }

    void onPushTrade(WTSTradeInfo* trade) override
    {
        check(std::string_view(trade->getTradeID()) == "offline-trade-001", "trade callback identity");
        ++trades;
    }

private:
    void empty(const WTSArray* rows)
    {
        check(rows && rows->size() == 0, "empty query snapshot");
        ++queries;
    }
};

void probeParser(const char* path)
{
    PluginLibrary library(path);
    const auto create = library.symbol<FuncCreateParser>("createParser");
    const auto destroy = library.symbol<FuncDeleteParser>("deleteParser");
    const auto bind = library.symbol<BindParserBackend>("bindQmtParserBackend");
    const auto pump = library.symbol<PumpParser>("pumpQmtParser");
    Quotes source;
    ParserSink spi;
    auto instance = createInstance(create, destroy);
    auto& api = *instance;
    api.registerSpi(&spi);
    check(!api.init(nullptr) && !api.connect() && !api.isConnected()
        && pump(&api) == ReadStatus::Disconnected, "parser requires a backend");
    check(bind(&api, &source) && !bind(&api, &source), "parser backend binds once");
    api.registerSpi(nullptr);
    check(api.init(nullptr) && !api.connect(), "parser requires SPI");
    api.registerSpi(&spi);
    check(api.connect() && api.isConnected(), "parser connect");
    check(pump(&api) == ReadStatus::Data && spi.quotes == 0, "ignore unsolicited quote");
    CodeSet symbols;
    symbols.insert("SSE.510300");
    api.subscribe(symbols);
    check(pump(&api) == ReadStatus::Data && spi.quotes == 1, "subscribed quote");
    api.unsubscribe(symbols);
    check(pump(&api) == ReadStatus::Data && spi.quotes == 1, "unsubscribed quote");
    source.status = ReadStatus::Disconnected;
    check(pump(&api) == ReadStatus::Disconnected && spi.closed == 1 && !api.isConnected(), "source lost");
    check(api.connect(), "reconnect");
    auto* borrowed = instance.get();
    std::thread other([&] { destroy(borrowed); });
    other.join();
    check(borrowed == instance.get() && api.isConnected(), "wrong owner cannot delete plugin");
    api.release();
    api.release();
    instance.reset();
    check(source.closed == 2, "no duplicate disconnect");
}

void probeHistory()
{
    History source;
    HistoryLoader loader(source);
    HistoryReader reader;
    IDataReader& historyReader = reader;
    historyReader.init(nullptr, nullptr);
    check(!historyReader.readKlineSlice(stockCode, KP_Minute1, 1), "reader requires host registration");
    historyReader.init(nullptr, nullptr, &loader);
    {
        WtRef<WTSKlineSlice> slice(historyReader.readKlineSlice(stockCode, KP_Minute1, 1));
        check(slice && slice->size() == 1 && slice->at(0)->time == 3610290932ULL
            && slice->at(0)->close == 4.45, "registered loader supplies reader slice");
    }

    IHisDataLoader& api = loader;
    std::vector<WTSBarStruct> rows;
    check(api.loadRawHisBars(&rows, stockCode, KP_Minute1, copyHistoryBars) && rows.size() == 2 && rows[0].close == 4.25, "raw bars");
    check(api.loadFinalHisBars(&rows, stockCode, KP_DAY, copyHistoryBars) && rows.size() == 2 && rows[0].close == 4.45, "final bars");
    rows.clear();
    check(!api.loadRawHisBars(&rows, "SZSE.STK.000000", KP_Minute1, copyHistoryBars) && rows.empty(), "missing history");
    source.unordered = true;
    check(!api.loadRawHisBars(&rows, stockCode, KP_Minute1, copyHistoryBars) && rows.empty(), "reject unordered history");
    std::size_t factors = 0;
    const auto feedFactors = [](void* output, const char* code, uint32_t* dates, double* values, uint32_t count) {
        check(std::string_view(code) == stockCode && count == 2 && dates[1] == tradingDate && values[1] == 1.1, "factor data");
        *static_cast<std::size_t*>(output) += count;
    };
    check(api.loadAllAdjFactors(&factors, feedFactors) && api.loadAdjFactors(&factors, stockCode, feedFactors)
        && factors == 4, "factor loading");
}

void probeTrader(const char* path)
{
    PluginLibrary library(path);
    const auto create = library.symbol<FuncCreateTrader>("createTrader");
    const auto destroy = library.symbol<FuncDeleteTrader>("deleteTrader");
    const auto bind = library.symbol<BindTraderBackend>("bindQmtTraderBackend");
    const auto pump = library.symbol<PumpTrader>("pumpQmtTrader");
    Trading backend;
    WtRef<WTSEntrust> order(WTSEntrust::create(stock, 100, 4.25, "SSE"));
    WtRef<WTSEntrustAction> action(WTSEntrustAction::create(stock, "SSE"));
    {
        auto instance = createInstance(create, destroy);
        auto& readOnly = *instance;
        TraderSink readSpi(readOnly);
        readOnly.registerSpi(&readSpi);
        readOnly.connect();
        check(!readOnly.init(nullptr) && !readOnly.isConnected() && readOnly.queryAccount() < 0 && readOnly.orderInsert(order.get()) < 0
            && pump(&readOnly) == ReadStatus::Disconnected, "trader requires a backend");
        check(bind(&readOnly, &backend, false) && !bind(&readOnly, &backend, true), "trader backend binds once");
        check(readOnly.init(nullptr), "initialize read-only trader");
        readOnly.registerSpi(&readSpi);
        readOnly.connect();
        check(readOnly.isConnected() && readSpi.logged, "read-only trader login");
        check(readOnly.orderInsert(order.get()) < 0 && readOnly.orderAction(action.get()) < 0
            && !backend.inserts && !backend.cancels, "read-only bind denies writes");
        readOnly.release();
        instance.reset();
    }

    auto instance = createInstance(create, destroy);
    auto& api = *instance;
    TraderSink spi(api);
    check(bind(&api, &backend, true), "bind simulated writes");
    check(api.init(nullptr) && api.queryAccount() < 0, "require login");
    api.registerSpi(&spi);
    backend.loginFails = true;
    api.connect();
    check(!spi.logged && api.queryOrders() < 0, "login failure");
    api.disconnect();
    backend.loginFails = false;
    api.connect();
    check(spi.logged && spi.queries == 1, "trader connect and reentrant login");
    check(api.queryAccount() == 0 && api.queryOrders() == 0 && api.queryTrades() == 0
        && spi.accounts == 1 && spi.queries == 3, "all trader queries");
    backend.queryFails = true;
    check(api.queryAccount() < 0 && spi.accounts == 1, "query failure has no success callback");
    backend.queryFails = false;

    char id[64]{};
    check(api.makeEntrustID(id, sizeof(id)), "make entrust ID");
    order->setEntrustID(id);
    check(api.orderInsert(order.get()) == 0 && spi.orders == 0, "acceptance is separate from order callback");
    check(pump(&api) == ReadStatus::Data && spi.orders == 1, "order callback");
    WtRef<WTSTradeInfo> trade(WTSTradeInfo::create(stock, "SSE"));
    trade->setTradeID("offline-trade-001");
    backend.pending.emplace_back(std::move(trade));
    check(pump(&api) == ReadStatus::Data && spi.trades == 1, "trade callback");
    action->setOrderID("offline-order-001");
    action->setActionFlag(WAF_MODIFY);
    check(api.orderAction(action.get()) < 0 && backend.cancels == 0, "unsupported action never dispatched");
    action->setActionFlag(WAF_CANCEL);
    check(api.orderAction(action.get()) == 0 && pump(&api) == ReadStatus::Data && spi.orders == 2, "cancel callback");
    check(pump(&api) == ReadStatus::Empty, "idle event source");

    bool staleAccessRejected = false;
    std::thread other([&] { staleAccessRejected = !api.isConnected() && api.orderInsert(order.get()) < 0; });
    other.join();
    check(staleAccessRejected && backend.inserts == 1, "wrong owner rejected");
    // 注销或断开前排队的旧会话回报在重新登录后不可见。
    backend.pending.emplace_back(WtRef<WTSTradeInfo>(WTSTradeInfo::create(stock, "SSE")));
    check(api.logout() == 0 && api.login("offline", "", "") == 0
        && pump(&api) == ReadStatus::Empty && spi.trades == 1, "logout fences pending events");

    backend.pending.emplace_back(WtRef<WTSTradeInfo>(WTSTradeInfo::create(stock, "SSE")));
    backend.online = false;
    check(pump(&api) == ReadStatus::Disconnected && spi.closed == 2 && api.queryAccount() < 0, "disconnect blocks query");
    check(backend.inserts == 1 && backend.cancels == 1, "no automatic write retries");
    backend.online = true;
    api.connect();
    check(pump(&api) == ReadStatus::Empty && spi.trades == 1, "disconnect fences pending events");
    backend.logoutFails = true;
    check(api.logout() < 0 && !api.isConnected() && api.orderInsert(order.get()) < 0,
        "failed logout closes write admission");
    api.release();
    instance.reset();
    check(backend.closed == 4, "no duplicate trader disconnect");
}
}

int main(int argc, char** argv)
{
    try
    {
        check(argc == 3, "usage: QmtCppAdaptersProbe <parser library> <trader library>");
        probeParser(argv[1]);
        probeHistory();
        probeTrader(argv[2]);
        std::cout << "PASS: IParserApi, IHisDataLoader and ITraderApi via offline backends\n";
    }
    catch (const std::exception& error)
    {
        std::cerr << error.what() << '\n';
        return 1;
    }
}
