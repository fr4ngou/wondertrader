// 运行真实 WtCore TraderAdapter，由 plugin_rpc.py 提供仅查询的替身账户。
#include <boost/noncopyable.hpp>
#include "../../../src/WtCore/TraderAdapter.h"
#include "../../../src/QmtAdapters/common/AdapterTypes.h"
#include "../../../src/Includes/WTSVariant.hpp"
#include "../../../src/WtCore/ITrdNotifySink.h"
#include "../../../src/WTSTools/WTSBaseDataMgr.h"
#include <atomic>
#include <chrono>
#include <fstream>
#include <thread>
#include <filesystem>
#include <iostream>
#include <string>

namespace
{
class RecoveryHostSink final : public wtp::ITrdNotifySink
{
public:
    explicit RecoveryHostSink(TraderAdapter& adapter) : adapter_(adapter) {}
    void on_order(uint32_t,const char*,bool,double,double,double,bool) override {}
    void on_trade(uint32_t,const char*,bool,double,double) override {}
    void on_channel_lost() override {}
    void on_channel_ready() override
    {
        const unsigned stage = ready.load() + 1;
        const char* code = "SSE.ETF.510300";
        auto orders = adapter_.getOrders("510300");
        bool owns = orders && orders->get(17);
        if (orders) orders->release();
        // 首次查到外部挂单、补回归属、次日空账户，各阶段均在真实宿主属主线程上验真。
        if (owns != (stage == 2) || adapter_.getUndoneQty(code) != (stage == 2 ? 100 : 0)
            || adapter_.getPosition(code,false) != (stage == 3 ? 0 : 700)
            || adapter_.getPosition(code,true) != (stage == 3 ? 0 : 420))
            correct = false;
        if (stage == 2) std::ofstream("host-day-ready").put('1');
        ready = stage;
    }
    std::atomic<unsigned> ready{0};
    std::atomic<bool> correct{true};
private:
    TraderAdapter& adapter_;
};
}

int main(int argc, char** argv)
{
    if (argc != 5)
    {
        std::cerr << "Usage: QmtTraderHostProbe ENDPOINT MODULE BINDING EXPECTED\n";
        return 2;
    }
    try
    {
        using namespace wtp;
        using guanheng::qmt::WtRef;
        const auto state = std::filesystem::current_path();
        const std::string expected = argv[4];
        WtRef<WTSVariant> config(WTSVariant::createObject());
        WtRef<WTSVariant> proxy(WTSVariant::createObject());
        config->append("module", argv[2]);
        config->append("binding_id", argv[3]);
        config->append("state_db", (state / (expected == "recovery" ? "host-recovery.sqlite3" : std::string(argv[3]) + ".sqlite3")).u8string().c_str());
        proxy->append("endpoint", argv[1]);
        proxy->append("ca_file", (state / "ca.pem").u8string().c_str());
        proxy->append("cert_file", (state / "client.pem").u8string().c_str());
        proxy->append("key_file", (state / "client.key").u8string().c_str());
        proxy->append("client_id_file", (state / "client.uuid").u8string().c_str());
        proxy->append("timeout_ms", 5000);
        config->append("proxy", proxy.get());

        TraderAdapter adapter;
        WTSBaseDataMgr data;
        RecoveryHostSink sink(adapter);
        if (expected == "recovery")
        {
            if (!data.loadCommodities("recovery-commodities.json") || !data.loadContracts("recovery-contracts.json"))
                return 1;
            adapter.addSink(&sink);
        }
        if (!adapter.init("acceptance", config.get(), expected == "recovery" ? &data : nullptr, nullptr))
            return expected == "invalid" && !adapter.run() ? 0 : 1;

        const bool started = adapter.run();
        if (expected == "recovery")
        {
            auto timeout = std::chrono::steady_clock::now() + std::chrono::seconds(8);
            while (sink.ready < 3 && std::chrono::steady_clock::now() < timeout)
                std::this_thread::sleep_for(std::chrono::milliseconds(10));
            adapter.release();
            return started && sink.ready == 3 && sink.correct ? 0 : 1;
        }
        const auto observed = adapter.state();
        const bool stillReady = expected != "ready" || (adapter.run() && adapter.state() == TraderAdapter::AS_ALLREADY);
        adapter.release();
        if (expected == "ready" && started && stillReady && observed == TraderAdapter::AS_ALLREADY)
            return 0;
        if (expected == "rejected" && !started && observed == TraderAdapter::AS_LOGINFAILED)
            return 0;
        if (expected == "legacy" && started && observed == TraderAdapter::AS_LOGINING)
            return 0;
        std::cerr << "Expected " << expected << ", observed state " << observed << ", started=" << started << '\n';
    }
    catch (const std::exception& error)
    {
        std::cerr << error.what() << '\n';
    }
    return 1;
}
