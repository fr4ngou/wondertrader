// 驱动实际 WT 回放器与动态 Reader。源只提供内存行情，不依赖 QMT。
#include "../../../src/WtBtCore/HisDataReplayer.h"
#include "../../../src/Includes/IDataReader.h"
#include "../../../src/Includes/WTSDataDef.hpp"
#include "../../../src/Includes/WTSVariant.hpp"
#include "../../../src/Share/DLLHelper.hpp"

#include <array>
#include <filesystem>
#include <iostream>
#include <memory>
#include <stdexcept>
#include <string_view>

namespace
{
constexpr const char* primary = "SSE.ETF.510300";
constexpr const char* secondary = "SSE.ETF.510500";
constexpr uint32_t firstDay = 20240103;

void check(bool ok, const char* message)
{
    if (!ok) throw std::runtime_error(message);
}

enum class TickResult { Empty, Actual, Failed };

class History final : public IBtDataLoader, public wtp::IHisDataLoader
{
public:
    explicit History(TickResult result = TickResult::Empty, bool hasBars = true)
        : result_(result), hasBars_(hasBars) {}
    void setTickResult(TickResult result) { result_ = result; }

    bool loadFinalHisBars(void* target, const char* code, WTSKlinePeriod period, wtp::FuncReadBars feed) override
    {
        if (!hasBars_) return false;
        std::array<WTSBarStruct, 3> rows;
        const uint32_t minute = std::string_view(code) == secondary ? 932 : 931;
        for (uint32_t i = 0; i < rows.size(); ++i)
        {
            auto& row = rows[i];
            row.date = firstDay + (period == KP_DAY ? i : 0);
            if (period != KP_DAY)
                row.time = (uint64_t(firstDay) - 19900000) * 10000 + minute + i;
            row.open = row.high = row.low = row.close = 2 + i;
            row.vol = 100;
        }
        feed(target, rows.data(), static_cast<uint32_t>(rows.size()));
        return true;
    }

    bool loadRawHisBars(void* target, const char* code, WTSKlinePeriod period, wtp::FuncReadBars feed) override
    { return loadFinalHisBars(target, code, period, feed); }

    bool loadAllAdjFactors(void*, wtp::FuncReadFactors) override { return true; }
    bool loadAdjFactors(void*, const char*, wtp::FuncReadFactors) override { return true; }
    bool isAutoTrans() override { return false; }

    bool loadRawHisTicks(void* target, const char*, uint32_t day, FuncReadTicks feed) override
    {
        if (result_ == TickResult::Failed) return false;
        if (result_ == TickResult::Empty) return true;
        WTSTickStruct tick;
        tick.action_date = tick.trading_date = day;
        tick.action_time = 93001000;
        tick.price = 90; // 真实 Tick 的价格与 OHLC 模拟输入明确区分。
        feed(target, &tick, 1);
        return true;
    }

private:
    TickResult result_; // 模拟成功空集、实际 Tick 和明确源失败。
    bool hasBars_; // 模拟首次读取主 K 线失败。
};

class ReaderSink final : public IDataReaderSink
{
public:
    explicit ReaderSink(const std::filesystem::path& base)
    {
        check(data_.loadSessions((base / "sessions.json").string().c_str()), "load sessions");
        check(data_.loadCommodities((base / "commodities.json").string().c_str()), "load commodities");
        check(data_.loadContracts((base / "contracts.json").string().c_str()), "load contracts");
        check(data_.loadHolidays((base / "holidays.json").string().c_str()), "load holidays");
    }

    void on_bar(const char*, WTSKlinePeriod, WTSBarStruct*) override {}
    void on_all_bar_updated(uint32_t) override {}
    IBaseDataMgr* get_basedata_mgr() override { return &data_; }
    IHotMgr* get_hot_mgr() override { return &hot_; }
    uint32_t get_date() override { return 20240108; }
    uint32_t get_min_time() override { return 1500; }
    uint32_t get_secs() override { return 0; }
    void reader_log(WTSLogLevel, const char*) override {}

private:
    WTSBaseDataMgr data_; // 本次合约、交易日和时段的替身基础资料。
    WTSHotMgr hot_; // 使用原生代码解析器，现金 ETF 不进行期货换月。
};

struct Release
{
    template<class T> void operator()(T* item) const { if (item) item->release(); }
};
template<class T> using WtRef = std::unique_ptr<T, Release>;

void readThroughDll(const char* library, const std::filesystem::path& base, const std::filesystem::path& work)
{
    auto handle = DLLHelper::load_library(library);
    check(handle != nullptr, "load QMT Reader DLL");
    const auto create = reinterpret_cast<FuncCreateDataReader>(DLLHelper::get_symbol(handle, "createDataReader"));
    const auto destroy = reinterpret_cast<FuncDeleteDataReader>(DLLHelper::get_symbol(handle, "deleteDataReader"));
    check(create && destroy, "find actual WT Reader factory");
    {
        ReaderSink sink(base);
        History source;
        WtRef<WTSVariant> cfg(WTSVariant::createObject());
        cfg->append("path", work.string().c_str());
        std::unique_ptr<IDataReader, FuncDeleteDataReader> reader(create(), destroy);
        check(bool(reader), "create actual WT Reader");
        reader->init(cfg.get(), &sink, &source);
        const auto daily = [&](uint64_t cutoff, unsigned count, uint32_t tail) {
            WtRef<WTSKlineSlice> slice(reader->readKlineSlice(primary, KP_DAY, 2, cutoff));
            check(slice && slice->size() == count && (!count || slice->at(count - 1)->date == tail),
                "Reader returned incorrect daily prefix");
        };
        daily(202401021500, 0, 0);
        daily(202401041459, 1, firstDay);
        daily(202401041500, 2, 20240104);
        daily(202401081500, 2, 20240105);
        // 一分钟前后均从已缓存的同一整窗切片。
        WtRef<WTSKlineSlice> none(reader->readKlineSlice(primary, KP_Minute1, 2, 202401030930));
        check(none && !none->size(), "Reader returned a future first m1 bar");
        WtRef<WTSKlineSlice> head(reader->readKlineSlice(primary, KP_Minute1, 2, 202401030931));
        check(head && head->size() == 1 && head->at(0)->time % 10000 == 931, "Reader wrong minute boundary");
    }
    DLLHelper::free_library(handle);
}

class ReplaySink final : public IDataSink
{
public:
    ReplaySink(HisDataReplayer& replay, bool testTicks)
        : replay_(replay), testTicks_(testTicks) {}

    void handle_init() override
    {
        if (testTicks_) replay_.sub_tick(1, primary);
        check(!replay_.get_kline_slice(primary, "m", 1, 1, true), "future first minute in on_init");
        check(!replay_.get_kline_slice(primary, "d", 1), "unclosed same-day daily in on_init");
        check(!replay_.get_kline_slice(primary, "m", 1), "zero cursor repeat admitted future minute");
    }

    void handle_tick(const char*, WTSTickData* tick, uint32_t) override
    {
        if (tick->price() == 90) ++actual;
        else ++synthetic;
    }

    void handle_bar_close(const char*, const char*, uint32_t, WTSBarStruct*) override {}
    void handle_session_begin(uint32_t) override {}
    void handle_session_end(uint32_t) override {}
    void handle_replay_done() override { done = true; }

    void handle_schedule(uint32_t, uint32_t minute) override
    {
        ++schedules;
        WtRef<WTSKlineSlice> current(replay_.get_kline_slice(primary, "m", 1));
        WtRef<WTSKlineSlice> late(replay_.get_kline_slice(secondary, "m", 1));
        check(current && current->at(0)->time % 10000 == minute, "closed minute absent in replay");
        check(minute == 931 ? !late : (late && late->at(0)->time % 10000 == minute),
            "late symbol crossed replay clock");
    }

    int actual = 0; // 交付真实 Tick 的次数。
    int synthetic = 0; // 交付 OHLC 模拟 Tick 的次数。
    int schedules = 0; // 成功到达的分钟调度次数。
    bool done = false; // 是否收到成功的回测完成回调。

private:
    HisDataReplayer& replay_; // 本次原生回放宿主，寿命覆盖回调。
    bool testTicks_; // 本轮是否启用真实 Tick 读取。
};

void replayThroughWt(TickResult result, const std::filesystem::path& base, const std::filesystem::path& work,
    bool hasBars = true)
{
    WtRef<WTSVariant> config(WTSVariant::createObject());
    auto* basefiles = WTSVariant::createObject();
    basefiles->append("session", (base / "sessions.json").string().c_str());
    basefiles->append("commodity", (base / "commodities.json").string().c_str());
    basefiles->append("contract", (base / "contracts.json").string().c_str());
    basefiles->append("holiday", (base / "holidays.json").string().c_str());
    config->append("basefiles", basefiles, false);
    config->append("fees", (base / "fees.json").string().c_str());
    config->append("path", work.string().c_str());
    config->append("tick", true);
    config->append("stime", uint64_t(202401030930));
    config->append("etime", uint64_t(202401030932));
    auto* history = WTSVariant::createObject();
    history->append("source", "qmt_proxy");
    config->append("history_loader", history, false);

    History source(result, hasBars);
    HisDataReplayer replay;
    ReplaySink sink(replay, true);
    replay.register_sink(&sink, "history_replay");
    check(replay.init(config.get(), nullptr, &source), "init native replay");
    check(replay.prepare(), "prepare native replay");
    replay.run();
    if (!hasBars)
    {
        check(!sink.done && sink.schedules == 0 && sink.synthetic == 0, "missing QMT main bars reported success");
        return;
    }
    if (result == TickResult::Failed)
    {
        check(replay.qmtHistoryTickFailed() && !sink.done && sink.schedules == 0 && sink.synthetic == 0,
            "failed QMT Tick query synthesized data or completed");
        source.setTickResult(TickResult::Actual);
        check(replay.prepare(), "restart replay after Tick source failure");
        replay.run();
        check(sink.schedules == 2 && sink.done && sink.actual == 1 && !replay.qmtHistoryTickFailed(),
            "failed Tick query was reused as an empty result on retry");
    }
    else
    {
        check(sink.schedules == 2 && sink.done && !replay.qmtHistoryTickFailed(), "replay did not complete");
        if (result == TickResult::Actual)
            check(sink.actual == 1, "last real Tick was replaced by synthetic pricing");
        else
            check(sink.actual == 0 && sink.synthetic > 0, "verified empty Tick page did not permit simulation");
    }
}
}

int main(int argc, char** argv)
{
    if (argc != 4) return 2;
    try
    {
        const std::filesystem::path base(argv[2]), work(argv[3]);
        readThroughDll(argv[1], base, work);
        replayThroughWt(TickResult::Empty, base, work);
        replayThroughWt(TickResult::Actual, base, work);
        replayThroughWt(TickResult::Failed, base, work);
        replayThroughWt(TickResult::Empty, base, work, false);
        std::cout << "PASS: QMT Reader and native replay cutoff, real/empty/failed Tick histories\n";
    }
    catch (const std::exception& error)
    {
        std::cerr << error.what() << '\n';
        return 1;
    }
}
