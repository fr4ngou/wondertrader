// 通过 WT 工厂加载指定 Parser，再单独查询同一 QMT 快照。程序仅依赖行情服务。
#include "../common/AdapterTypes.h"
#include "../common/GrpcValues.h"
#include "../sdk/Connection.h"
#include "../../Includes/IParserApi.h"
#include "../../Includes/WTSDataDef.hpp"
#include "../../Includes/WTSVariant.hpp"
#include "../../Share/DLLHelper.hpp"
#include "qmt/proxy/v1/market.grpc.pb.h"
#include <grpcpp/grpcpp.h>
#include <rapidjson/document.h>
#include <rapidjson/istreamwrapper.h>
#include <condition_variable>
#include <filesystem>
#include <fstream>
#include <iomanip>
#include <iostream>
#include <mutex>
#include <optional>

namespace
{
using namespace guanheng::qmt;
namespace fs = std::filesystem;
namespace wire = ::qmt::proxy::v1;

WtRef<wtp::WTSVariant> readConfig(const fs::path& file)
{
    std::ifstream stream(file, std::ios::binary);
    requireSource(stream.is_open(), "cannot open client.json");
    rapidjson::IStreamWrapper input(stream);
    rapidjson::Document json;
    json.ParseStream<rapidjson::kParseValidateEncodingFlag>(input);
    requireSource(!json.HasParseError() && json.IsObject(), "invalid client.json");
    WtRef<wtp::WTSVariant> root(wtp::WTSVariant::createObject()), proxy(wtp::WTSVariant::createObject());
    for (const auto key : {"endpoint","ca_file","cert_file","key_file","client_id_file"})
    {
        auto item = json.FindMember(key);
        requireSource(item != json.MemberEnd() && item->value.IsString(), "client.json credential field missing");
        proxy->append(key,item->value.GetString());
    }
    auto timeout = json.FindMember("timeout_ms");
    requireSource(timeout != json.MemberEnd() && timeout->value.IsUint() && timeout->value.GetUint()>0, "invalid timeout_ms");
    proxy->append("timeout_ms",timeout->value.GetUint());
    root->append("proxy",proxy.get());
    return root;
}

class Sink final : public wtp::IParserSpi
{
public:
    void handleSymbolList(const wtp::WTSArray*) override {}
    wtp::IBaseDataMgr* getBaseDataMgr() override { return nullptr; }
    void handleQuote(wtp::WTSTickData* tick,uint32_t flag) override
    {
        std::lock_guard<std::mutex> lock(mutex_);
        if (!first_ && tick && flag==0) first_ = tick->getTickStruct();
        changed_.notify_all();
    }
    void handleParserLog(wtp::WTSLogLevel level,const char* message) override
    {
        std::lock_guard<std::mutex> lock(mutex_);
        std::cerr << message << '\n';
        if (level >= wtp::LL_ERROR) error_ = true;
        changed_.notify_all();
    }
    wtp::WTSTickStruct first(std::chrono::milliseconds limit)
    {
        std::unique_lock<std::mutex> lock(mutex_);
        changed_.wait_for(lock,limit,[&] { return first_ || error_; });
        requireSource(first_.has_value() && !error_,"no valid first WT tick before timeout");
        return *first_;
    }
    void checkShutdown()
    {
        std::lock_guard<std::mutex> lock(mutex_);
        requireSource(!error_,"Parser reported an error during subscription or shutdown");
    }
private:
    std::mutex mutex_;                       // 保护工作线程发布的行情与错误。
    std::condition_variable changed_;        // 首个回调或错误时唤醒验收线程。
    std::optional<wtp::WTSTickStruct> first_; // 按值保留 WT 实际收到的首个快照。
    bool error_ = false;                     // 含同步退订、释放阶段的错误。
};

class Module
{
public:
    explicit Module(const fs::path& file)
    {
#ifdef _WIN32
        handle_ = LoadLibraryW(fs::absolute(file).c_str());
#else
        handle_ = DLLHelper::load_library(fs::absolute(file).c_str());
#endif
        requireSource(handle_ != nullptr,"cannot load Parser DLL or its dependencies");
    }
    ~Module() { DLLHelper::free_library(handle_); }
    auto parser()
    {
        auto create = reinterpret_cast<FuncCreateParser>(DLLHelper::get_symbol(handle_,"createParser"));
        auto remove = reinterpret_cast<FuncDeleteParser>(DLLHelper::get_symbol(handle_,"deleteParser"));
        requireSource(create && remove,"standard WT Parser factories missing");
        auto destroy = [remove](wtp::IParserApi* api) { api->release(); remove(api); };
        std::unique_ptr<wtp::IParserApi,decltype(destroy)> result(create(),destroy);
        requireSource(bool(result),"WT createParser failed");
        return result;
    }
private:
    DllHandle handle_{};                     // 工厂和 SPI 析构完成后才卸载 DLL。
};

wire::Tick snapshot(wire::MarketDataService::Stub& source,const std::string& symbol,std::chrono::milliseconds limit)
{
    grpc::ClientContext ctx;
    ctx.set_deadline(std::chrono::system_clock::now()+limit);
    wire::GetSnapshotRequest request;
    request.add_instruments()->set_stock_code(symbol);
    wire::SnapshotResult result;
    const auto status = source.GetSnapshot(&ctx,request,&result);
    if (!status.ok()) throw std::runtime_error("GetSnapshot failed: "+status.error_message());
    requireSource(result.ticks_size()==1 && result.unavailable_size()==0 &&
                  result.ticks(0).instrument().stock_code()==symbol,"QMT snapshot unavailable for the requested symbol");
    return result.ticks(0);
}

bool matches(const wtp::WTSTickStruct& wt,const wire::Tick& tick)
{
    auto time = shanghaiTime(tick.time_ms());
    if (qmtCode(wt.exchg,wt.code)!=tick.instrument().stock_code() || time.date!=wt.action_date ||
        time.time!=wt.action_time || tick.trading_day()!=wt.trading_date || tick.last()!=wt.price ||
        tick.open()!=wt.open || tick.high()!=wt.high || tick.low()!=wt.low || tick.previous_close()!=wt.pre_close ||
        tick.volume()!=wt.total_volume || tick.amount()!=wt.total_turnover) return false;
    for (int i=0; i<10; ++i)
    {
        const auto& bid = tick.bids().levels();
        const auto& ask = tick.asks().levels();
        if (wt.bid_prices[i]!=(i<bid.size()?bid[i].price():0) || wt.ask_prices[i]!=(i<ask.size()?ask[i].price():0) ||
            wt.bid_qty[i]!=(i<bid.size()?bid[i].quantity():0) || wt.ask_qty[i]!=(i<ask.size()?ask[i].quantity():0))
            return false;
    }
    return true;
}

void run(const fs::path& library,const fs::path& config,const std::string& symbol)
{
    auto exchange = wtExchange(symbol);
    auto root = readConfig(config);
    auto cfg = ConnectionConfig::fromVariant(root->get("proxy"));
    auto source = wire::MarketDataService::NewStub(openChannel(cfg));
    const auto before = snapshot(*source,symbol,cfg.timeout);
    Module module(library);
    Sink sink;
    auto parser = module.parser();
    parser->registerSpi(&sink);
    requireSource(parser->init(root.get()),"Parser init failed");
    wtp::CodeSet codes;
    codes.insert((exchange+"."+symbol.substr(0,6)).c_str());
    parser->subscribe(codes);
    requireSource(parser->connect(),"Parser connect failed");
    auto tick = sink.first(cfg.timeout);
    auto after = snapshot(*source,symbol,cfg.timeout);
    parser->unsubscribe(codes);
    parser.reset();
    sink.checkShutdown();
    requireSource(matches(tick,before) || matches(tick,after),
                  "no matching source snapshot; market advanced between observations or WT fields differ");
    std::cout << std::setprecision(17) << "{\"result\":\"PASS\",\"symbol\":\"" << symbol
              << "\",\"trading_day\":" << tick.trading_date << ",\"action_date\":" << tick.action_date
              << ",\"action_time\":" << tick.action_time << ",\"last\":" << tick.price
              << ",\"volume\":" << tick.total_volume << ",\"amount\":" << tick.total_turnover << "}\n";
}
}

#ifdef _WIN32
int wmain(int argc,wchar_t** argv)
#else
int main(int argc,char** argv)
#endif
{
    try
    {
        if (argc!=4) throw std::invalid_argument("usage: QmtParserSmoke <Parser DLL> <client.json> <510300.SH>");
        run(argv[1],argv[2],std::filesystem::path(argv[3]).u8string());
        return 0;
    }
    catch (const std::exception& ex) { std::cerr << ex.what() << '\n'; return 1; }
}
