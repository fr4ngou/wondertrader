#include "../common/AdapterTypes.h"
#include "../../Includes/IParserApi.h"
#include <thread>
#include "QuoteConversion.h"
#include "../common/ClientState.h"
#include "../common/RetainedValue.h"
#include "../common/StreamWatchdog.h"
#include <map>
#include <fstream>
#include "../sdk/Connection.h"
#include "../../Includes/WTSDataDef.hpp"
#include "../../Includes/WTSVariant.hpp"
#include "qmt/proxy/v1/market.grpc.pb.h"

#include <grpcpp/grpcpp.h>
#include <atomic>
#include <condition_variable>
#include <mutex>
#include <set>

namespace guanheng::qmt
{
namespace wire = ::qmt::proxy::v1;
class LiveParser final : public wtp::IParserApi
{
public:
    ~LiveParser() override { disconnect(); }

    void registerSpi(wtp::IParserSpi* spi) override { spi_ = spi; }

    bool init(wtp::WTSVariant* settings) override
    {
        try
        {
            requireSource(settings && settings->get("proxy"), "missing proxy configuration");
            auto cfg = settings->get("proxy");
            config_ = ConnectionConfig::fromVariant(cfg);
            client_ = loadClientId(std::filesystem::u8path(cfg->getString("client_id_file")));
            capture_status_ = std::filesystem::u8path(settings->getString("capture_status_dir"));
            full_market_ = settings->getBoolean("full_market");
            requireSource(!full_market_ || !capture_status_.empty(), "market scope requires a capture directory");
            channel_ = openChannel(config_, false);
            quotes_ = wire::MarketDataService::NewStub(channel_);
            return true;
        }
        catch (const std::exception& ex) { log(ex.what()); return false; }
    }

    bool connect() override
    {
        if (current_ == this) return !stopping_;
        std::lock_guard<std::mutex> lifecycle(lifecycleMutex_);
        std::lock_guard<std::mutex> lock(mutex_);
        if (!quotes_ || !spi_)
            return false;
        if (worker_.joinable())
            return !stopping_;
        stopping_ = false;
        worker_ = std::thread([this] { run(); });
        return true;
    }

    bool disconnect() override
    {
        // 行情回调可以发起停机，外部宿主负责随后等待回收。
        std::unique_lock<std::mutex> lifecycle(lifecycleMutex_, std::defer_lock);
        if (current_ != this) lifecycle.lock();
        {
            std::lock_guard<std::mutex> lock(mutex_);
            stopping_ = true;
            if (reading_)
                reading_->TryCancel();
            wake_.notify_all();
        }
        if (current_ != this && worker_.joinable()) worker_.join();
        return true;
    }
    void release() override { disconnect(); }
    bool isConnected() override { return connected_; }
    void subscribe(const wtp::CodeSet& codes) override { update(codes, true); }
    void unsubscribe(const wtp::CodeSet& codes) override { update(codes, false); }

private:
    void log(const char* text) const { if (spi_) spi_->handleParserLog(wtp::LL_ERROR, text); }

    void markCaptureGap(uint32_t day)
    {
        if (!day || day == capture_gap_day_) return;
        std::ofstream file(capture_status_ / (std::to_string(day) + ".log"), std::ios::app);
        file << "gap\n";
        if (file) capture_gap_day_ = day;
        else log("QMT capture gap status could not be written");
    }

    void captureGap()
    {
        if (capture_status_.empty()) return;
        auto ms = std::chrono::duration_cast<std::chrono::milliseconds>(
            std::chrono::system_clock::now().time_since_epoch()).count();
        const auto stamp = shanghaiTime(ms);
        if (stamp.time >= 93000000 && stamp.time <= 151500000)
            markCaptureGap(stamp.date);
    }

    void captureProgress(const wire::Tick& last, uint64_t count)
    {
        if (capture_status_.empty()) return;
        if (last.trading_day() != capture_day_)
        {
            capture_day_ = last.trading_day();
            capture_ticks_ = 0;
            capture_next_ = {};
        }
        capture_ticks_ += count;
        const auto now = std::chrono::steady_clock::now();
        if (now >= capture_next_)
        {
            std::ofstream file(capture_status_ / (std::to_string(capture_day_) + ".log"), std::ios::app);
            file << "data " << last.time_ms() << ' ' << capture_ticks_ << '\n';
            if (!file) log("QMT capture progress could not be written");
            capture_next_ = now + std::chrono::seconds(5);
        }
    }

    void update(const wtp::CodeSet& codes, bool add)
    {
        std::set<std::string> parsed;
        bool skipped = false;
        for (const auto& code : codes)
        {
            std::string symbol(code.c_str());
            auto dot = symbol.find('.');
            auto exchange = symbol.substr(0, dot);
            auto security = dot == std::string::npos ? std::string{} : symbol.substr(dot + 1);
            if ((exchange != "SSE" && exchange != "SZSE") || security.size() != 6 ||
                security.find_first_not_of("0123456789") != std::string::npos)
            {
                skipped = true;
                continue;
            }
            parsed.insert(qmtCode(exchange, security));
        }
        if (skipped)
            log("QMT parser skipped unsupported contracts; only SSE/SZSE six-digit securities are supported");
        std::lock_guard<std::mutex> lock(mutex_);
        bool changed = false;
        for (const auto& s : parsed)
            changed |= add ? desired_.insert(s).second : desired_.erase(s) != 0;
        if (changed && reading_)
            reading_->TryCancel();
        wake_.notify_all();
    }

    grpc::Status close(const wire::Subscription& key)
    {
        grpc::ClientContext ctx;
        ctx.set_deadline(std::chrono::system_clock::now() + config_.timeout);
        google::protobuf::Empty response;
        return quotes_->CloseSubscription(&ctx, key, &response);
    }

    grpc::Status set(const wire::Subscription& key, const std::set<std::string>& selection)
    {
        wire::SetSubscriptionRequest request;
        *request.mutable_subscription() = key;
        if (full_market_)
        {
            request.add_markets("SH");
            request.add_markets("SZ");
        }
        else
        {
            for (const auto& code : selection)
                request.add_instruments()->set_stock_code(code);
        }
        grpc::ClientContext ctx;
        ctx.set_deadline(std::chrono::system_clock::now() + config_.timeout);
        wire::Subscription handle;
        auto result = quotes_->SetSubscription(&ctx, request, &handle);
        if (result.ok())
            requireSource(handle.client_id() == key.client_id() && handle.revision() == key.revision() &&
                handle.subscription_id() == key.subscription_id(), "proxy returned different subscription identity");
        return result;
    }

    grpc::Status watch(const wire::Subscription& key, const std::set<std::string>& selection, std::string& cursor, bool& baseline, bool& retriedPrecondition)
    {
        grpc::ClientContext ctx;
        StreamWatchdog watchdog(ctx, config_.stream_idle_timeout);
        {
            std::lock_guard<std::mutex> lock(mutex_);
            if (stopping_ || desired_ != selection)
                return grpc::Status(grpc::StatusCode::CANCELLED, "subscription changed");
            reading_ = &ctx;
        }
        struct Reset {
            LiveParser& owner;
            ~Reset() { std::lock_guard<std::mutex> lock(owner.mutex_); owner.reading_ = nullptr; }
        } reset{*this};
        wire::WatchTicksRequest request;
        *request.mutable_subscription() = key;
        request.set_after_cursor(cursor);
        request.set_accept_capture_gaps(!capture_status_.empty());
        auto reader = quotes_->WatchTicks(&ctx, request);
        wire::QuoteFrame frame;
        while (reader->Read(&frame))
        {
            watchdog.progress();
            if (!connected_.exchange(true))
                spi_->handleEvent(wtp::WPE_Connect, 0);
            if (frame.has_heartbeat())
                continue;
            requireSource(frame.has_batch() && !frame.batch().cursor().empty(), "incomplete quote stream frame");
            const auto& batch = frame.batch();
            requireSource(batch.kind() == (baseline ? wire::QUOTE_BATCH_KIND_INCREMENTAL : wire::QUOTE_BATCH_KIND_SNAPSHOT),
                          "quote increment before baseline or unexpected second baseline");
            requireSource(!batch.snapshot_complete() || !baseline, "invalid quote baseline boundary");
            if (batch.capture_gap())
            {
                requireSource(baseline && batch.ticks().empty(), "invalid capture gap frame");
                captureGap();
            }
            const wire::Tick* last = nullptr;
            uint64_t delivered = 0;
            for (const auto& quote : frame.batch().ticks())
            {
                {
                    std::lock_guard<std::mutex> lock(mutex_);
                    if (stopping_ || selection != desired_)
                        return grpc::Status(grpc::StatusCode::CANCELLED, "subscription changed");
                }
                const auto& code = quote.instrument().stock_code();
                if (!selection.count(code))
                {
                    // WT 的合约表在启动时加载。目录后来新增的代码不能中断其余行情。
                    requireSource(full_market_, "quote outside subscription");
                    if (unknown_contracts_.insert(code).second)
                        log(("QMT skipped tick without WT contract: " + code).c_str());
                    continue;
                }
                WtRef<wtp::WTSTickData> row(new RetainedValue<wtp::WTSTickData>());
                auto& tick = row->getTickStruct();
                try
                {
                    tick = toWtTick(quote);
                    auto& previous = counters_[quote.instrument().stock_code()];
                    if (baseline && previous.day == tick.trading_date)
                    {
                        if (tick.total_volume < previous.volume || tick.total_turnover < previous.amount)
                        {
                            spi_->handleParserLog(wtp::LL_WARN, "QMT intraday quote counters regressed");
                            if (!capture_status_.empty()) markCaptureGap(tick.trading_date);
                            continue;
                        }
                        tick.volume = tick.total_volume - previous.volume;
                        tick.turn_over = tick.total_turnover - previous.amount;
                    }
                    else if (!capture_status_.empty() && baseline && tick.action_time < 93100000)
                    {
                        // 开盘第一条累计成交归入开盘分钟。盘中重连的缺口交给盘后核对。
                        tick.volume = tick.total_volume;
                        tick.turn_over = tick.total_turnover;
                    }
                    previous = {tick.trading_date, tick.total_volume, tick.total_turnover};
                }
                catch (const std::invalid_argument& ex)
                {
                    if (!capture_status_.empty()) markCaptureGap(quote.trading_day());
                    log(ex.what());
                    continue;
                }
                spi_->handleQuote(row.get(), 0);
                last = &quote;
                ++delivered;
            }
            if (batch.snapshot_complete()) baseline = true;
            if (last && batch.kind() == wire::QUOTE_BATCH_KIND_INCREMENTAL)
            {
                retriedPrecondition = false;
                captureProgress(*last, delivered);
            }
            cursor = batch.cursor();
        }
        return reader->Finish();
    }

    void run()
    {
        current_ = this;
        counters_.clear();
        wire::Subscription key;
        key.set_client_id(client_);
        std::set<std::string> applied, pending;
        std::string cursor;
        bool updating = false, baseline = false, retriedPrecondition = false;
        try
        {
            captureGap(); // 盘中启动时，起始快照不足以证明此前行情完整。
            while (!stopping_)
            {
                std::set<std::string> desired;
                {
                    std::unique_lock<std::mutex> lock(mutex_);
                    if (key.subscription_id().empty() && desired_.empty())
                        wake_.wait(lock, [&] { return stopping_ || !desired_.empty(); });
                    desired = desired_;
                }
                if (stopping_)
                    break;
                grpc::Status status;
                if (!updating && desired.empty())
                {
                    status = close(key);
                    if (status.ok() || status.error_code() == grpc::StatusCode::NOT_FOUND)
                    {
                        key.clear_subscription_id();
                        key.set_revision(0);
                        applied.clear();
                        cursor.clear();
                        baseline = false;
                        retriedPrecondition = false;
                        continue;
                    }
                }
                else if (updating || desired != applied)
                {
                    if (!updating)
                    {
                        if (pending != desired) retriedPrecondition = false;
                        if (key.subscription_id().empty())
                            key.set_subscription_id(newUuid());
                        key.set_revision(key.revision() + 1);
                        pending = desired;
                        updating = true;
                    }
                    // 未确定响应前保持相同 UUID、版本和集合，避免并发退订改写在途请求。
                    status = set(key, pending);
                    if (status.ok())
                    {
                        updating = false;
                        applied = pending;
                        counters_.clear();
                        cursor.clear();
                        baseline = false;
                        if (!connected_.exchange(true))
                            spi_->handleEvent(wtp::WPE_Connect, 0);
                        continue;
                    }
                }
                else
                    status = watch(key, applied, cursor, baseline, retriedPrecondition);

                if (status.error_code() == grpc::StatusCode::CANCELLED)
                {
                    std::lock_guard<std::mutex> lock(mutex_);
                    if (stopping_ || desired_ != desired) continue;
                }
                if (status.error_code() == grpc::StatusCode::PERMISSION_DENIED ||
                    status.error_code() == grpc::StatusCode::UNAUTHENTICATED ||
                    status.error_code() == grpc::StatusCode::INVALID_ARGUMENT)
                    throw std::runtime_error(status.error_message());
                if (status.error_code() == grpc::StatusCode::OUT_OF_RANGE)
                {
                    captureGap();
                    cursor.clear();
                    baseline = false;
                    counters_.clear();
                    log("QMT quote cursor expired; resetting the quote baseline");
                }
                else if (status.error_code() == grpc::StatusCode::NOT_FOUND)
                {
                    captureGap();
                    key.clear_subscription_id();
                    key.set_revision(0);
                    applied.clear();
                    cursor.clear();
                    baseline = false;
                    updating = false;
                }
                else if (status.error_code() == grpc::StatusCode::FAILED_PRECONDITION)
                {
                    // 仅允许对陈旧/过期订阅重建一次；持续的上游前置条件错误不再无限重试。
                    if (retriedPrecondition)
                        throw std::runtime_error(status.error_message());
                    retriedPrecondition = true;
                    log(("QMT rebuilding quote subscription after precondition failure (" + status.error_message() + ")").c_str());
                    captureGap();
                    key.clear_subscription_id();
                    key.set_revision(0);
                    applied.clear();
                    cursor.clear();
                    baseline = false;
                    updating = false;
                }
                else if (!status.ok())
                {
                    log(status.error_message().c_str());
                    if (connected_.exchange(false))
                        spi_->handleEvent(wtp::WPE_Close, -1);
                }
                std::unique_lock<std::mutex> lock(mutex_);
                wake_.wait_for(lock, std::chrono::seconds(1), [&] { return stopping_.load() || desired_ != desired; });
            }
        }
        catch (const std::exception& ex) { captureGap(); log(ex.what()); }
        if (!key.subscription_id().empty())
        {
            auto result = close(key);
            if (!result.ok() && result.error_code()!=grpc::StatusCode::NOT_FOUND)
                log("QMT Proxy did not confirm subscription closure");
        }
        if (connected_.exchange(false))
            spi_->handleEvent(wtp::WPE_Close, 0);
    }

    struct Counters
    {
        uint32_t day = 0;    // 上一份观测的交易日。
        double volume = 0;   // 该证券当日累计成交股数或份额。
        double amount = 0;   // 该证券当日累计成交额，元。
    };
    std::map<std::string, Counters> counters_; // 工作线程按证券维护，只在连续游标间计算增量。
    wtp::IParserSpi* spi_ = nullptr;                     // WT 在初始化前注册，释放时等待工作线程退出。
    bool full_market_ = false;
    std::set<std::string> unknown_contracts_;
    ConnectionConfig config_{};                         // 此实例的 mTLS 凭据和超时。
    std::shared_ptr<grpc::Channel> channel_;             // 本实例复用的 gRPC 通道。
    std::unique_ptr<wire::MarketDataService::Stub> quotes_; // 生成的行情客户端。
    std::string client_;                                // 实例跨重启复用的 UUID。
    std::filesystem::path capture_status_;              // 可选的采集状态目录，由部署端准备。
    uint32_t capture_day_ = 0;                          // 当前统计所属的来源交易日。
    uint32_t capture_gap_day_ = 0;                      // 已记录行情缺口的交易日。
    uint64_t capture_ticks_ = 0;                        // 当前进程处理的当日增量条数。
    std::chrono::steady_clock::time_point capture_next_; // 下一次写入进度的最早时间。
    std::atomic<bool> connected_{false}, stopping_{false}; // 连接及排空状态。
    std::thread worker_;                                // 串行拥有订阅修订、读游标和 WT 行情回调。
    inline static thread_local LiveParser* current_ = nullptr; // 识别行情回调中的停机重入。
    std::mutex lifecycleMutex_;                           // 外部线程串行发起运行和回收。
    std::mutex mutex_;                                  // 跨线程保护期望集合及活动流。
    std::condition_variable wake_;                      // 更改集合及停机时唤醒。
    std::set<std::string> desired_;                     // 客户端期望订阅的证券全集。
    grpc::ClientContext* reading_ = nullptr;             // 受锁保护，在流结束前可请求取消。
};

extern "C" EXPORT_FLAG wtp::IParserApi* createParser()
{
    try { return new LiveParser(); }
    catch (...) { return nullptr; }
}

extern "C" EXPORT_FLAG void deleteParser(wtp::IParserApi*& api)
{
    delete api;
    api = nullptr;
}
}
