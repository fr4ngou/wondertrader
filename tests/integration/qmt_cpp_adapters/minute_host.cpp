// 模拟 QuoteFactory 收到切片 Tick，使用真实 WT writer、reader 和 CTA 分钟调度。
#include <boost/noncopyable.hpp>
#include "../../../src/WtCore/CtaStraBaseCtx.h"
#include "../../../src/WtCore/WtCtaEngine.h"
#include "../../../src/WTSTools/WTSBaseDataMgr.h"
#include "../../../src/WTSTools/WTSHotMgr.h"
#include "../../../src/Includes/IDataReader.h"
#include "../../../src/Includes/IDataWriter.h"
#include "../../../src/Includes/WTSDataDef.hpp"
#include "../../../src/Includes/WTSVariant.hpp"
#include "../../../src/QmtAdapters/common/AdapterTypes.h"
#include <filesystem>
#include <iostream>

using namespace wtp;
using guanheng::qmt::WtRef;
extern "C" IDataReader* createDataReader();
extern "C" void deleteDataReader(IDataReader*);
extern "C" IDataWriter* createWriter();
extern "C" void deleteWriter(IDataWriter*&);
namespace {
struct Writer {
    IDataWriter* instance = createWriter();
    ~Writer() { deleteWriter(instance); }
};
constexpr uint32_t day = 20240105;
constexpr auto symbol = "SSE.ETF.510300";
void expect(bool ok, const char* message) { if (!ok) throw std::runtime_error(message); }
struct Engine : WtCtaEngine {
    void bind(WTSBaseDataMgr& base, WTSHotMgr& hot) { _base_data_mgr = &base; _hot_mgr = &hot; }
};
struct Strategy : CtaStraBaseCtx {
    Strategy(Engine& engine) : CtaStraBaseCtx(&engine, "minute_test", 0)
    {
        _main_key = std::string(symbol) + "#m1";
        _kline_tags[_main_key]._notify = true;
    }
    void on_bar_close(const char*, const char*, WTSBarStruct* bar) override { closed.push_back(*bar); }
    void on_calculate(uint32_t, uint32_t minute) override { scheduled.push_back(minute); }
    void stra_log_debug(const char*) override {}
    std::vector<WTSBarStruct> closed;     // WT 实际交付的闭合 K 线。
    std::vector<uint32_t> scheduled;      // 主 K 线驱动的实际策略调度。
};
struct Feed : IDataReaderSink, IDataWriterSink {
    WTSBaseDataMgr base;
    WTSHotMgr hot;
    Engine engine;
    Strategy strategy{engine};
    IDataReader* reader = createDataReader();
    uint32_t minute = 930;
    uint32_t forwarded = 0;
    Feed() { engine.bind(base, hot); }
    ~Feed() { deleteDataReader(reader); }
    IBaseDataMgr* getBDMgr() override { return &base; }
    IBaseDataMgr* get_basedata_mgr() override { return &base; }
    IHotMgr* get_hot_mgr() override { return &hot; }
    uint32_t get_date() override { return day; }
    uint32_t get_min_time() override { return minute; }
    uint32_t get_secs() override { return 0; }
    uint32_t getTradingDate(const char*) override { return day; }
    CodeSet* getSessionComms(const char*) override { return nullptr; }
    bool canSessionReceive(const char*) override { return true; }
    void reader_log(WTSLogLevel, const char*) override {}
    void outputLog(WTSLogLevel, const char*) override {}
    void on_bar(const char* code, WTSKlinePeriod period, WTSBarStruct* bar) override {
        expect(period == KP_Minute1, "unexpected period");
        strategy.on_bar(code, "m", 1, bar);
    }
    void on_all_bar_updated(uint32_t time) override { strategy.on_schedule(day, time); }
    void broadcastTick(WTSTickData* row) override {
        ++forwarded;
        auto clock = row->actiontime()/100000;
        if (clock > minute) { minute = clock; reader->onMinuteEnd(day, clock); }
    }
    void broadcastOrdQue(WTSOrdQueData*) override {}
    void broadcastOrdDtl(WTSOrdDtlData*) override {}
    void broadcastTrans(WTSTransData*) override {}
};
}
int main(int argc, char** argv) {
    try {
        if (argc != 3 && (argc != 4 || std::string(argv[3]) != "--async")) return 2;
        const bool async = argc == 4;
        auto base = std::filesystem::absolute(argv[1]);
        auto work = std::filesystem::absolute(argv[2]);
        expect(std::filesystem::create_directory(work), "expected fresh test directory");
        std::filesystem::current_path(work);
        Feed feed;
        expect(feed.base.loadSessions((base/"sessions.json").string().c_str()) &&
               feed.base.loadCommodities((base/"commodities.json").string().c_str()) &&
               feed.base.loadContracts((base/"contracts.json").string().c_str()), "cannot load ETF base files");
        WtRef<WTSVariant> cfg(WTSVariant::createObject());
        cfg->append("path", (work/"storage").string().c_str());
        cfg->append("groupsize", 100);
        cfg->append("async", async);
        feed.reader->init(cfg.get(), &feed);
        WtRef<WTSKlineSlice> warm(feed.reader->readKlineSlice(symbol, KP_Minute1, 1, 202401050930));
        Writer writer;
        expect(writer.instance->init(cfg.get(), &feed), "writer init failed");
        auto contract = feed.base.getContract("510300", "SSE");
        expect(contract != nullptr, "test ETF missing from contract definitions");
        int index = 0;
        for (uint32_t time : {93010000u, 93050000u, 93110000u, 93210000u}) {
            WtRef<WTSTickData> tick(WTSTickData::create("510300"));
            auto& row = tick->getTickStruct();
            strcpy(row.exchg, "SSE");
            row.action_date = row.trading_date = day;
            row.action_time = time;
            row.price = 4.0 + (++index) * .125;
            row.volume = index == 1 ? 0 : 100;
            row.turn_over = row.volume * row.price;
            row.total_volume = index * 100;
            tick->setContractInfo(contract);
            expect(writer.instance->writeTick(tick.get(), 0), "writer rejected tick");
        }
        writer.instance->release();
        writer.instance->release();
        expect(feed.forwarded == 4 && feed.strategy.scheduled == std::vector<uint32_t>{931,932}, "missing CTA minute schedules");
        expect(feed.strategy.closed.size() == 2 && feed.strategy.closed[0].close == 4.25 &&
               feed.strategy.closed[0].vol == 100 && feed.strategy.closed[1].close == 4.375,
               "WT minute bars differ from input");
        std::cout << "WT " << (async ? "async" : "sync") << " writer -> reader -> CTA on_calculate: 09:31, 09:32\n";
        return 0;
    } catch (const std::exception& ex) { std::cerr << ex.what() << '\n'; return 1; }
}
