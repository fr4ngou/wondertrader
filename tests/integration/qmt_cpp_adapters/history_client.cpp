// 驱动两个 Porter 共用的实际 C++ 加载器；命令行只接收测试证书路径。
#include "../../../src/QmtAdapters/history/PorterHistory.h"
#include <iostream>
#include <stdexcept>
#include <vector>

using namespace guanheng::qmt;
using namespace wtp;

int main(int argc, char** argv)
{
    if (argc != 5) return 2;
    auto cfg = WTSVariant::createObject();
    auto conn = WTSVariant::createObject();
    conn->append("endpoint", argv[1]);
    conn->append("ca_file", argv[2]);
    conn->append("cert_file", argv[3]);
    conn->append("key_file", argv[4]);
    conn->append("timeout_ms", 5000);
    auto symbols = WTSVariant::createArray();
    symbols->append("SSE.ETF.510300");
    auto source = WTSVariant::createObject();
    source->append("source", "qmt_proxy");
    source->append("window_start_ms", int64_t(1704159000000)); // 上海 2024-01-02 09:30
    source->append("window_end_ms", int64_t(1704159600000));
    source->append("proxy", conn, false);
    source->append("symbols", symbols, false);
    cfg->append("history_loader", source, false);
    auto logger = [](const char* msg) { std::cerr << msg << '\n'; };
    HistoryRouting route;
    if (route.configure(cfg, true, logger) || !route.rejected || !route.configure(cfg, false, logger))
        return 3;
    if (!route.backend->covers(202401020930, 202401020940) ||
        route.backend->covers(202401020930, 202401020941))
        return 4;
    cfg->release();

    std::vector<WTSBarStruct> bars;
    auto feed = [](void* out, WTSBarStruct* rows, uint32_t count) {
        static_cast<std::vector<WTSBarStruct>*>(out)->assign(rows, rows + count);
    };
    if (!route.backend->bars(&bars, "SSE.ETF.510300-", KP_Minute5, feed, true) || bars.size() != 2 ||
        bars.front().date != 20240102 || bars.front().time != 3401020935 ||
        bars.back().time != 3401020940 || bars.back().close != 3.5 || bars.back().vol != 1000)
        return 5;
    bars.clear();
    if (route.backend->bars(&bars, "SSE.ETF.510300", KP_Minute1, feed, true) || !bars.empty())
        return 6;
    std::vector<double> factors;
    auto feedFactors = [](void* out, const char*, uint32_t*, double* values, uint32_t count) {
        static_cast<std::vector<double>*>(out)->assign(values, values + count);
    };
    if (!route.backend->factors(&factors, "", feedFactors) || factors != std::vector<double>{1.25, 2.5})
        return 7;
    std::vector<WTSTickStruct> ticks;
    auto feedTicks = [](void* out, WTSTickStruct* rows, uint32_t count) {
        static_cast<std::vector<WTSTickStruct>*>(out)->assign(rows, rows + count);
    };
    if (!route.backend->ticks(&ticks, "SSE.ETF.510300", 20240102, feedTicks) || ticks.size() != 2 ||
        ticks.front().action_time != 93000000 || ticks.back().volume != 100)
        return 8;
    ticks.clear();
    if (!route.backend->ticks(&ticks, "SSE.ETF.510500", 20240102, feedTicks) || !ticks.empty())
        return 9;
    if (route.backend->ticks(&ticks, "SSE.ETF.510050", 20240102, feedTicks) || !ticks.empty())
        return 10;
}
