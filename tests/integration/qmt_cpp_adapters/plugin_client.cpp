// 标准 WT 工厂 + mTLS RPC；写入只交给由 plugin_rpc.py 启动的临时替身。
#include "../../../src/QmtAdapters/common/AdapterTypes.h"
#include "../../../src/Includes/ITraderApi.h"
#include "../../../src/Includes/WTSTradeDef.hpp"
#include "../../../src/Includes/WTSCollection.hpp"
#include <thread>
#include "../../../src/Includes/IParserApi.h"
#include "../../../src/Includes/IBaseDataMgr.h"
#include "../../../src/Includes/WTSContractInfo.hpp"
#include "../../../src/Includes/WTSVariant.hpp"
#include "../../../src/Includes/WTSDataDef.hpp"
#include "../../../src/Includes/WTSError.hpp"

#include <atomic>
#include <fstream>
#include <chrono>
#include <condition_variable>
#include <filesystem>
#include <iostream>
#include <mutex>
#include <stdexcept>

using namespace wtp;
using guanheng::qmt::WtRef;
extern "C" IParserApi* createParser();
extern "C" void deleteParser(IParserApi*&);
extern "C" ITraderApi* createTrader();
extern "C" void deleteTrader(ITraderApi*&);
extern "C" int qmtChannelState(const char*) noexcept;
extern "C" int qmtStopTrader(const char*) noexcept;

namespace
{
void expect(bool ok, const char* reason) { if (!ok) throw std::runtime_error(reason); }

void configureMockWrites(WTSVariant* cfg)
{
    WtRef<WTSVariant> target(WTSVariant::createObject());
    target->append("source_id","offline");
    target->append("binding_id","offline-test");
    target->append("active_trade_route","local_paper");
    target->append("route_epoch",7);
    target->append("paper_ledger_generation","mock-ledger");
    cfg->append("expected",target.get());
    cfg->append("run_id","11111111111111111111111111111111");
    cfg->append("writes_enabled",true);
}

class Contracts : public IBaseDataMgr
{
public:
    WtRef<WTSContractInfo> etf{WTSContractInfo::create("510300","ETF","SSE","ETF")};
    WTSContractInfo* getContract(const char* code,const char* exchg,uint32_t) override
    { return std::string(code)=="510300" && std::string(exchg)=="SSE" ? etf.get() : nullptr; }
    WTSCommodityInfo* getCommodity(const char*) override { return nullptr; }
    WTSCommodityInfo* getCommodity(const char*,const char*) override { return nullptr; }
    WTSArray* getContracts(const char*,uint32_t) override {return nullptr;}
    WTSSessionInfo* getSession(const char*) override {return nullptr;}
    WTSSessionInfo* getSessionByCode(const char*,const char*) override {return nullptr;}
    WTSArray* getAllSessions() override {return nullptr;}
    bool isHoliday(const char*,uint32_t,bool) override {return false;}
    uint32_t calcTradingDate(const char*,uint32_t,uint32_t,bool) override {return 0;}
    uint64_t getBoundaryTime(const char*,uint32_t,bool,bool) override {return 0;}
};

class ParserSink : public IParserSpi
{
public:
    void handleSymbolList(const WTSArray*) override {}
    void handleParserLog(WTSLogLevel,const char* text) override
    {
        std::lock_guard<std::mutex> lock(mutex);
        if (text && std::string(text) == "persistent upstream precondition")
        {
            persistentFailure = true;
            cv.notify_all();
        }
        std::cerr << text << '\n';
    }
    IBaseDataMgr* getBaseDataMgr() override {return nullptr;}
    void handleQuote(WTSTickData* quote,uint32_t flag) override
    {
        std::lock_guard<std::mutex> lock(mutex);
        expect(flag==0 && std::string(quote->code())=="510300" && quote->totalvolume()==(ticks==3 ? 7 : 200+ticks), "invalid live quote");
        // 初次快照与过期后新基线都没有可证明的单笔增量；连续游标重连须保留前值。
        expect(quote->volume()==(ticks==1 ? 1 : 0) && quote->turnover()==(ticks==1 ? 4.25 : 0),
               "incorrect quote volume/turnover delta");
        const auto& book = quote->getTickStruct();
        if (ticks < 3) expect(book.bid_prices[0]==4.12 && book.bid_qty[0]==5000 && book.bid_qty[1]==0,
                              "invalid auction depth");
        ++ticks; cv.notify_all();
    }
    int ticks=0;
    bool persistentFailure=false;
    std::mutex mutex;
    std::condition_variable cv;
};

class TraderSink : public ITraderSpi
{
public:
    explicit TraderSink(ITraderApi& api): trader(api) {}
    IBaseDataMgr* getBaseDataMgr() override {return &contracts;}
    void handleTraderLog(WTSLogLevel,const char* text) override {std::cerr << text << '\n';}
    void handleEvent(WTSTraderEvent event,int32_t code) override
    { if(event==WTE_Connect) expect(code==0 && trader.login("","","")==0,"trader login failed"); }
    void onLoginResult(bool ok,const char*,uint32_t day) override
    { expect(ok && day==20260105 && trader.queryPositions()==0 && trader.queryOrders()==0 && trader.queryTrades()==0 &&
             trader.queryAccount()==0,"nested account startup query failed"); }
    void onRspAccount(WTSArray* a) override
    { expect(a->size()==1 && static_cast<WTSAccountInfo*>(a->at(0))->getAvailable()==700,"invalid cash result"); ++accounts; }
    void onRspPosition(const WTSArray* a) override
    {
        expect(a->size()==1,"missing position"); auto v=static_cast<WTSPositionItem*>(*a->begin());
        expect(v->getContractInfo()==contracts.etf.get() && v->getTotalPosition()==100 && v->getAvailPosition()==75,
               "invalid holdings conversion");
    }
    void onRspOrders(const WTSArray* a) override {expect(a && a->size()==0,"expected empty orders");}
    void onRspTrades(const WTSArray* a) override {expect(a && a->size()==0,"expected empty fills");}
    void onPushOrder(WTSOrderInfo* row) override
    {
        std::lock_guard<std::mutex> lock(mutex);
        expect(row->getContractInfo()==contracts.etf.get() && std::string(row->getUserTag())=="test.1","order association missing");
        lastOrder=row->getOrderID(); cv.notify_all();
    }
    void onPushTrade(WTSTradeInfo* fill) override
    {
        std::lock_guard<std::mutex> lock(mutex);
        expect(fill->getContractInfo()==contracts.etf.get() && fill->getVolume()==100 && std::string(fill->getUserTag())=="test.1",
               "fill projection failed");
        ++fills; cv.notify_all();
    }
    void onRspEntrust(WTSEntrust* row, WTSError* error) override
    {
        if (!error) return;
        expect(error->getErrorCode()==WEC_ORDERINSERT && row->getContractInfo()==contracts.etf.get() &&
               row->getVolume()==100 && row->getPrice()==4.25 && row->getPriceType()==WPT_LIMITPRICE &&
               std::this_thread::get_id()!=caller,"bad placement failure callback");
        ++failures;
        std::string tag(row->getUserTag());
        if (tag=="unknown" || tag=="still-unknown" || tag=="heartbeat-unknown") ++reconciled;
    }
    const std::thread::id caller = std::this_thread::get_id();
    std::atomic<int> failures{0}, reconciled{0};
    ITraderApi& trader;
    Contracts contracts;
    std::atomic<int> accounts{0};
    int fills=0;
    std::string lastOrder;
    std::mutex mutex;
    std::condition_variable cv;
};

// plugin_client.cpp 的私有替身用例。阶段文件在临时配对目录，不属于真实账户状态。
class RecoverySink final : public TraderSink
{
public:
    explicit RecoverySink(ITraderApi& api) : TraderSink(api) {}
    void onLoginResult(bool ok,const char*,uint32_t day) override
    {
        expect(ok && (day==20260105 || day==20260106),"unexpected recovery trading day");
        expectedDay = day;
        expect(trader.queryPositions()==0 && trader.queryOrders()==0 && trader.queryTrades()==0 &&
               trader.queryAccount()==0,"incomplete recovery baseline");
        date = day;
    }
    void handleEvent(WTSTraderEvent event,int32_t code) override
    {
        if (event == WTE_Close) ++lost;
        TraderSink::handleEvent(event, code);
    }
    void onRspPosition(const WTSArray* a) override
    {
        if (expectedDay == 20260106)
        {
            expect(a && a->size()==0, "fresh next-day session retained a closed position");
            return;
        }
        expect(a && a->size()==1,"missing intraday sell fixture");
        auto row=static_cast<WTSPositionItem*>(*a->begin());
        expect(row->getTotalPosition()==700 && row->getAvailPosition()==420 &&
            row->getDirection()==WDT_LONG && row->getNewPosition()==0,"overnight 900, now 700, sellable 420");
    }
    void onRspOrders(const WTSArray* a) override
    {
        if (a->size()==0) return;
        auto* row=static_cast<WTSOrderInfo*>(*a->begin());
        expect(a->size()==1 && std::string(row->getOrderID())=="recovery-7","bad order snapshot");
        if (std::string(row->getUserTag())=="otp.acceptance.17") ++owned;
        else { expect(!*row->getUserTag(),"unknown order owner"); ++anonymous; }
    }
    void onTraderError(WTSError*,void*) override { ++errors; }
    unsigned expectedDay = 0; // 登录回调正在交付的交易日。
    std::atomic<unsigned> date{0}, owned{0}, anonymous{0}, errors{0}, lost{0};
};

template<class F> void awaitRecovery(F predicate, const char* reason)
{
    auto end=std::chrono::steady_clock::now()+std::chrono::seconds(8);
    while (!predicate())
    {
        expect(std::chrono::steady_clock::now()<end,reason);
        std::this_thread::sleep_for(std::chrono::milliseconds(10));
    }
}

void recoveryProbe(const std::string& endpoint,const std::filesystem::path& path)
{
    WtRef<WTSVariant> cfg(WTSVariant::createObject()), proxy(WTSVariant::createObject());
    proxy->append("endpoint",endpoint.c_str());
    proxy->append("ca_file",(path/"ca.pem").u8string().c_str());
    proxy->append("cert_file",(path/"client.pem").u8string().c_str());
    proxy->append("key_file",(path/"client.key").u8string().c_str());
    proxy->append("client_id_file",(path/"client.uuid").u8string().c_str());
    proxy->append("timeout_ms",500);
    proxy->append("stream_idle_timeout_ms",3000);
    cfg->append("proxy",proxy.get());
    cfg->append("state_db",(path/"recovery.db").u8string().c_str());
    cfg->append("binding_id","offline-test");
    configureMockWrites(cfg.get());
    cfg->append("process_generation","mock-process");
    auto run = cfg->getString("run_id");
    std::string originalEntrust;
    for (int session = 0; session < 4; ++session)
    {
        ITraderApi* trader=createTrader();
        RecoverySink sink(*trader);
        expect(trader->init(cfg.get()),"recovery trader init failed");
        expect(qmtChannelState(run.c_str())==0 && qmtChannelState("other")==-1,"unverified trader marked ready");
        trader->registerSpi(&sink);
        trader->connect();
        awaitRecovery([&]{return sink.date==(session == 3 ? 20260106 : 20260105);},"missing initial baseline");
        WtRef<WTSEntrust> order(WTSEntrust::create("510300",100,4.25,"SSE"));
        order->setPriceType(WPT_LIMITPRICE);
        order->setUserTag("otp.acceptance.17");
        order->setContractInfo(sink.contracts.etf.get());
        if (session != 1)
            expect(trader->makeEntrustID(order->getEntrustID(),64),"missing recovery entrust id");
        if (session == 0)
        {
            awaitRecovery([&]{return qmtChannelState(run.c_str())==20260105;},"missing ready heartbeat");
            expect(trader->orderInsert(order.get())==0,"initial simulated placement failed");
            originalEntrust=order->getEntrustID();
        }
        else if (session == 1)
        {
            expect(sink.anonymous==1 && sink.owned==0, "initial snapshot must precede first ownership record");
            awaitRecovery([&]{return sink.lost==1;}, "late attribution did not close the stale session");
            expect(qmtChannelState(run.c_str())==-2, "late attribution must still require restart");
            expect(!trader->isConnected() && !trader->makeEntrustID(order->getEntrustID(),64),
                   "stale attribution left writes open");
        }
        else if (session == 2)
        {
            auto signal=[&](const char* name){std::ofstream file(path/name); expect(bool(file),"cannot signal mock");};
            awaitRecovery([&]{return sink.owned==1;},"identical order not restored with original WT tag");
            expect(trader->orderInsert(order.get())==0,"missing placement acknowledgement");
            awaitRecovery([&]{return sink.failures==1;},"first replay record enabled writes");
            signal("next-report");
            awaitRecovery([&]{return sink.errors==1;},"last replay record missing");
            expect(trader->orderInsert(order.get())==0,"missing placement acknowledgement");
            awaitRecovery([&]{return sink.failures==2;},"last replay event enabled writes without heartbeat");
            expect(qmtChannelState(run.c_str())==0,"replaying channel marked ready");
            signal("caught-up");
            WtRef<WTSEntrustAction> cancel(WTSEntrustAction::create("510300","SSE"));
            cancel->setActionFlag(WAF_CANCEL);
            cancel->setOrderID("recovery-7");
            cancel->setEntrustID(originalEntrust.c_str());
            awaitRecovery([&]{return trader->orderAction(cancel.get())==0;},"restored order could not be canceled by original id");
            // 服务器必须在同一条流持续推心跳超过两个普通 RPC 期限，随后才允许日切。
            awaitRecovery([&]{return std::filesystem::exists(path/"healthy-long-stream");},"healthy stream expired at unary deadline");
            expect(qmtChannelState(run.c_str())==20260105,"confirmed trading day unavailable");
            signal("rollover");
            awaitRecovery([&]{return sink.lost==1;}, "day change did not close the stale session");
            expect(qmtChannelState(run.c_str())==-2, "day change did not quarantine the managed account channel");
            expect(sink.date==20260105 && trader->orderInsert(order.get())==0 && trader->orderAction(cancel.get())<0,
                "old WT session remained writable after rollover");
            awaitRecovery([&]{return sink.failures==3;},"rollover placement not rejected");
        }
        else
        {
            expect(sink.date==20260106, "fresh WT session did not read the new trading day");
            std::ofstream(path/"new-day-heartbeat").close();
            awaitRecovery([&]{return qmtChannelState(run.c_str())==20260106;},"new-day heartbeat missing");
            expect(trader->orderInsert(order.get())==0, "new-day placement not admitted after baseline and heartbeat");
            std::ofstream(path/"silence").close();
            awaitRecovery([&]{return std::filesystem::exists(path/"idle-reconnected");}, "stalled report stream did not reconnect with cursor");
        }
        expect(qmtStopTrader(run.c_str())==1 && !trader->isConnected(),"managed stop did not drain the trader");
        trader->release(); deleteTrader(trader);
        expect(qmtChannelState(run.c_str())==-1,"stale trader instance remained registered");
        if (session == 0)
            std::filesystem::copy_file(path/"recovery.db",path/"host-recovery.sqlite3");
    }
}

void probe(const std::string& end,const std::filesystem::path& path)
{
    WtRef<WTSVariant> cfg(WTSVariant::createObject()), proxy(WTSVariant::createObject());
    proxy->append("endpoint",end.c_str());
    proxy->append("ca_file",(path/"ca.pem").u8string().c_str());
    proxy->append("cert_file",(path/"client.pem").u8string().c_str());
    proxy->append("key_file",(path/"client.key").u8string().c_str());
    proxy->append("client_id_file",(path/"client.uuid").u8string().c_str());
    proxy->append("timeout_ms",1500);
    cfg->append("proxy",proxy.get());
    cfg->append("state_db",(path/"state.db").u8string().c_str());
    cfg->append("binding_id","offline-test");
    IParserApi* parser=createParser(); ParserSink quotes;
    parser->registerSpi(&quotes);
    expect(parser->init(cfg.get()),"parser init failed");
    CodeSet assets; assets.insert("SSE.510300"); assets.insert("CFFEX.IF2601");
    parser->subscribe(assets); expect(parser->connect(),"parser connect failed");
    {
        std::unique_lock<std::mutex> lock(quotes.mutex);
        expect(quotes.cv.wait_for(lock,std::chrono::seconds(15),[&]{return quotes.ticks==4;}),"no stream tick");
    }
    parser->unsubscribe(assets); parser->release(); deleteParser(parser);
    expect(!parser,"parser still allocated");

    // 持续的上游 FAILED_PRECONDITION 只能触发一次订阅重建，随后必须停止重试并报错。
    for (const auto* code : {"SSE.510500", "SSE.510050"})
    {
        IParserApi* persistentParser=createParser(); ParserSink persistentSink;
        persistentParser->registerSpi(&persistentSink);
        expect(persistentParser->init(cfg.get()),"persistent parser init failed");
        CodeSet failing; failing.insert(code);
        persistentParser->subscribe(failing); expect(persistentParser->connect(),"persistent parser connect failed");
        {
            std::unique_lock<std::mutex> lock(persistentSink.mutex);
            expect(persistentSink.cv.wait_for(lock,std::chrono::seconds(10),[&]{return persistentSink.persistentFailure;}),
                   "persistent precondition error did not stop parser");
        }
        persistentParser->release(); deleteParser(persistentParser);
        expect(!persistentParser,"persistent parser still allocated");
    }

    for (bool writes : {false,true})
    {
        if (writes) { configureMockWrites(cfg.get()); cfg->append("process_generation","mock-process"); }
        ITraderApi* trader=createTrader(); TraderSink sink(*trader);
        expect(trader->init(cfg.get()),"trader init failed"); trader->registerSpi(&sink);
        trader->connect();
        awaitRecovery([&]{return sink.accounts==1;},"account callbacks failed");
        WtRef<WTSEntrust> order(WTSEntrust::create("510300",100,4.25,"SSE"));
        order->setPriceType(WPT_LIMITPRICE); order->setUserTag("test.1"); order->setContractInfo(sink.contracts.etf.get());
        if (!writes)
        {
            expect(!trader->makeEntrustID(order->getEntrustID(),64) && trader->orderInsert(order.get())==0,"read-only acknowledgement");
            awaitRecovery([&]{return sink.failures==1;},"missing read-only rejection");
        }
        else
        {
            awaitRecovery([&]{return qmtChannelState(cfg->getString("run_id").c_str())==20260105;},"no heartbeat");
            auto place = [&](const char* tag) {
                expect(trader->makeEntrustID(order->getEntrustID(),64),"no entrust id");
                order->setUserTag(tag);
                expect(trader->orderInsert(order.get())==0,"placement acknowledgement missing");
            };
            place("gate");
            awaitRecovery([&]{return sink.failures==1;},"missing pre-dispatch rejection");
            place("unsent");
            awaitRecovery([&]{return sink.failures==2;},"missing NOT_CALLED rejection");
            place("unknown");
            expect(sink.failures==2,"unknown reported as rejected");
            expect(trader->orderInsert(order.get())==0,"lookup rejection lost acknowledgement");
            awaitRecovery([&]{return sink.reconciled==1;},"missing lookup rejection");
            expect(trader->orderInsert(order.get())==0,"repeat lookup lost acknowledgement");
            place("still-unknown");
            expect(sink.failures==3,"still-unknown reported as rejected");
            expect(trader->orderInsert(order.get())==0,"still-unknown retry lost acknowledgement");
            expect(sink.failures==3 && sink.reconciled==1,"still-unknown must keep pending identity without rejecting");
            place("test.1");
            const std::string acceptedEntrust = order->getEntrustID();
            awaitRecovery([&]{return sink.reconciled==2;},"missing reconciled rejection");
            expect(sink.failures==4,"duplicate rejection");
            std::unique_lock<std::mutex> lock(sink.mutex);
            expect(sink.cv.wait_for(lock,std::chrono::seconds(8),[&]{return !sink.lastOrder.empty() && sink.fills==1;}),
                   "missing simulated reports");
            auto broker=sink.lastOrder; lock.unlock();
            // 仅保持回报流心跳，不重查也不下下一笔单，验证 UNKNOWN -> NOT_CALLED 仍会异步送达且只回报一次。
            place("heartbeat-unknown");
            awaitRecovery([&]{return sink.reconciled==3;},"heartbeat did not reconcile UNKNOWN -> NOT_CALLED");
            std::this_thread::sleep_for(std::chrono::milliseconds(150));
            expect(sink.failures==5 && sink.reconciled==3,"heartbeat reconciliation duplicated rejection");
            WtRef<WTSEntrustAction> cancel(WTSEntrustAction::create("510300","SSE"));
            cancel->setActionFlag(WAF_CANCEL); cancel->setOrderID(broker.c_str()); cancel->setEntrustID(acceptedEntrust.c_str());
            expect(trader->orderAction(cancel.get())<0,"confirmed unsent cancel reported as successful");
            expect(trader->orderAction(cancel.get())==0,"explicit second cancel failed");
            expect(trader->orderAction(cancel.get())==0,"confirmed cancel retry failed");
        }
        trader->registerSpi(nullptr);
        expect(!trader->isConnected(),"trader retained a detached WT SPI");
        trader->release(); deleteTrader(trader);
        expect(!trader,"trader still allocated");
    }
}
}
#ifdef _WIN32
int wmain(int argc,wchar_t** argv)
#else
int main(int argc,char** argv)
#endif
{
    if (argc<3) return 2;
    try {
        const auto endpoint = std::filesystem::path(argv[1]).u8string();
        if (endpoint.rfind("127.0.0.1:",0)!=0) return 2;
        if (argc==4 && std::filesystem::path(argv[3])=="trade-recovery") {
            recoveryProbe(endpoint,argv[2]);
            return 0;
        }
        if (argc!=3) return 2;
        probe(endpoint,argv[2]);
        std::cout << "QMT plugin probe passed\n";
        return 0;
    }
    catch(const std::exception& ex) {std::cerr << ex.what() << '\n'; return 1;}
}
