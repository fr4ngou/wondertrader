#include "PorterHistory.h"
#include "../sdk/Connection.h"
#include "../parser/QuoteConversion.h"
#include "qmt/proxy/v1/history.grpc.pb.h"
#include <grpcpp/grpcpp.h>

#include <charconv>
#include <limits>
#include <set>
#include <vector>

namespace guanheng::qmt
{
namespace
{
namespace pb = ::qmt::proxy::v1;
using Range = pb::TimeRange;

std::int64_t number(wtp::WTSVariant* cfg, const char* field)
{
    auto text = cfg->getString(field);
    std::int64_t value = 0;
    const auto end = text.data() + text.size();
    auto parsed = std::from_chars(text.data(), end, value);
    requireSource(parsed.ec == std::errc{} && parsed.ptr == end && value > 0, field);
    return value;
}

std::int64_t dayStart(unsigned day)
{
    std::tm local{};
    local.tm_year = int(day / 10000) - 1900;
    local.tm_mon = int(day / 100 % 100) - 1;
    local.tm_mday = int(day % 100);
#ifdef _WIN32
    auto utc = _mkgmtime(&local);
#else
    auto utc = timegm(&local);
#endif
    std::int64_t ms = (static_cast<std::int64_t>(utc) - 8 * 3600) * 1000;
    requireSource(shanghaiTime(ms).date == day, "Invalid WT history trading day");
    return ms;
}

std::int64_t wtMinute(uint64_t datetime)
{
    auto hhmm = datetime % 10000;
    requireSource(datetime / 10000 <= 99991231 && hhmm / 100 < 24 && hhmm % 100 < 60, "Invalid WT time range");
    return dayStart(static_cast<unsigned>(datetime / 10000)) + (hhmm / 100 * 60 + hhmm % 100) * 60000;
}

std::string stockCode(const std::string& wt)
{
    auto first = wt.find('.');
    auto last = wt.rfind('.');
    requireSource(first != std::string::npos && (first == last ||
        (wt.substr(first + 1, last - first - 1) == "ETF" || wt.substr(first + 1, last - first - 1) == "STK")),
        "Unsupported WT stock or ETF identifier");
    return qmtCode(wt.substr(0, first), wt.substr(last + 1));
}

pb::HistoryQuery query(const std::string& code, std::int64_t start, std::int64_t end)
{
    pb::HistoryQuery request;
    request.mutable_instrument()->set_stock_code(code);
    request.mutable_range()->set_start_ms(start);
    request.mutable_range()->set_end_ms(end);
    return request;
}

// 同一次读取固定版本、覆盖与总截止。出错前的分页只存储在调用栈中。
template<class Page, class Fetch, class Consume>
void readPages(pb::HistoryQuery& q, std::chrono::milliseconds timeout, Fetch fetch, Consume consume)
{
    const auto deadline = std::chrono::system_clock::now() + timeout;
    std::string version;
    std::int64_t scanned = q.range().start_ms();
    std::set<std::string> tokens;
    do
    {
        grpc::ClientContext ctx;
        ctx.set_deadline(deadline);
        Page page;
        auto status = fetch(ctx, page);
        if (!status.ok())
            throw std::runtime_error("QMT history RPC failed: " + std::to_string(status.error_code()) + " " + status.error_message());
        const auto& info = page.info();
        requireSource(!info.source_version().empty() && (version.empty() || version == info.source_version()),
                      "QMT history source version changed");
        requireSource(info.has_scanned() && info.gaps().empty() &&
            info.scanned().start_ms() >= q.range().start_ms() && info.scanned().start_ms() <= scanned &&
            info.scanned().end_ms() >= scanned && info.scanned().end_ms() <= q.range().end_ms(),
            "Incomplete QMT history coverage");
        version = info.source_version();
        scanned = info.scanned().end_ms();
        consume(page);
        q.set_page_token(info.next_page_token());
        requireSource(q.page_token().empty() || tokens.insert(q.page_token()).second, "QMT history cursor repeated");
    } while (!q.page_token().empty());
    requireSource(scanned == q.range().end_ms(), "QMT history ended before requested window");
}

class GrpcHistory final : public PorterHistory
{
public:
    GrpcHistory(wtp::WTSVariant* cfg, Log log) : config_(ConnectionConfig::fromVariant(cfg->get("proxy"))),
        stub_(pb::HistoryService::NewStub(openChannel(config_))),
        start_(number(cfg, "window_start_ms")), end_(number(cfg, "window_end_ms")), log_(log)
    {
        requireSource(start_ < end_, "Invalid history_loader window");
        const auto first = shanghaiTime(start_).date;
        requireSource(first >= 19900101 && shanghaiTime(end_ - 1).date <= 20991231, "Unsupported WT date");
        if (cfg->has("allow_download_if_missing"))
        {
            auto value = cfg->getString("allow_download_if_missing");
            requireSource(value == "true" || value == "false" || value == "0" || value == "1",
                          "allow_download_if_missing must be boolean");
            download_ = value == "true" || value == "1";
        }
        auto symbols = cfg->get("symbols");
        requireSource(symbols && symbols->isArray() && symbols->size(), "history_loader.symbols must list WT securities");
        std::set<std::string> seen;
        for (unsigned i = 0; i < symbols->size(); ++i)
        {
            auto code = symbols->get(i)->asString();
            requireSource(seen.insert(stockCode(code)).second, "Duplicate history security");
            symbols_.push_back(std::move(code));
        }
    }

    bool covers(uint64_t start, uint64_t end) const override
    {
        try { return start <= end && start_ <= wtMinute(start) && end_ >= wtMinute(end); }
        catch (const std::exception& e) { log_(e.what()); return false; }
    }

    bool bars(void* obj, const char* code, wtp::WTSKlinePeriod period, wtp::FuncReadBars cb, bool final) override
    {
        try
        {
            requireSource(code && *code && cb, "Missing history bar callback or security");
            std::string wt(code);
            pb::QueryBarsRequest request;
            auto adj = pb::ADJUSTMENT_RAW;
            if (wt.back() == '-' || wt.back() == '+')
            {
                if (final) adj = wt.back() == '-' ? pb::ADJUSTMENT_FORWARD_RATIO : pb::ADJUSTMENT_BACKWARD_RATIO;
                wt.pop_back();
            }
            *request.mutable_query() = query(stockCode(wt), start_, end_);
            request.set_allow_download_if_missing(download_);
            request.set_adjustment(adj);
            int minutes = 0;
            switch (period)
            {
            case wtp::KP_DAY: request.set_period(pb::BAR_PERIOD_DAY); break;
            case wtp::KP_Minute1: minutes = 1; request.set_period(pb::BAR_PERIOD_MINUTE); break;
            case wtp::KP_Minute5: minutes = 5; request.set_period(pb::BAR_PERIOD_MINUTE_5); break;
            default: throw std::invalid_argument("Unsupported WT history period");
            }
            std::vector<wtp::WTSBarStruct> rows;
            int64_t previous = -1;
            readPages<pb::BarPage>(*request.mutable_query(), config_.timeout,
                [&](auto& ctx, auto& page) { return stub_->QueryBars(&ctx, request, &page); },
                [&](const auto& page) {
                    for (const auto& bar : page.bars())
                    {
                        auto ms = bar.start_ms();
                        requireSource(ms >= page.info().scanned().start_ms() && ms < page.info().scanned().end_ms()
                            && ms > previous && ms % 60000 == 0, "Invalid QMT bar time or ordering");
                        previous = ms;
                        auto sh = shanghaiTime(ms);
                        requireSource(sh.date == bar.trading_day() && (minutes || sh.time == 0), "Invalid QMT bar trading day");
                        requireSource(std::isfinite(bar.open()) && std::isfinite(bar.close()) && std::isfinite(bar.low()) &&
                            std::isfinite(bar.high()) && std::isfinite(bar.amount()) && bar.amount() >= 0 && bar.low() > 0 &&
                            bar.low() <= std::min(bar.open(), bar.close()) && bar.high() >= std::max(bar.open(), bar.close()),
                            "Invalid source OHLC or turnover");
                        wtp::WTSBarStruct out;
                        out.date = sh.date;
                        if (minutes)
                        {
                            auto close = shanghaiTime(ms + minutes * 60000);
                            out.time = (uint64_t(close.date) - 19900000) * 10000 + close.time / 100000;
                        }
                        out.open = bar.open(); out.close = bar.close();
                        out.high = bar.high(); out.low = bar.low();
                        out.money = bar.amount(); out.vol = wtQuantity(bar.volume());
                        rows.push_back(out);
                    }
                });
            if (rows.empty()) return false;
            requireSource(rows.size() <= UINT32_MAX, "WT history count overflow");
            cb(obj, rows.data(), static_cast<uint32_t>(rows.size()));
            return true;
        }
        catch (const std::exception& e) { log_(e.what()); return false; }
    }

    bool factors(void* obj, const char* code, wtp::FuncReadFactors cb) override
    {
        try
        {
            requireSource(code && cb, "Missing adjustment callback");
            auto names = *code ? std::vector<std::string>{code} : symbols_;
            struct Factors { std::vector<unsigned> days; std::vector<double> values; };
            std::vector<Factors> result(names.size());
            for (size_t i = 0; i < names.size(); ++i)
            {
                // WT 要求自上市以来的累计因子，不能把预热窗口的起点视作无除权事件。
                auto request = query(stockCode(names[i]), dayStart(19900101), end_);
                auto& values = result[i];
                double cumulative = 1;
                readPages<pb::AdjustmentFactorPage>(request, config_.timeout,
                    [&](auto& ctx, auto& page) { return stub_->QueryAdjustmentFactors(&ctx, request, &page); },
                    [&](const auto& page) {
                        for (const auto& factor : page.factors())
                        {
                            auto ms = dayStart(factor.effective_day());
                            requireSource(ms >= page.info().scanned().start_ms() && ms < page.info().scanned().end_ms()
                                && (values.days.empty() || values.days.back() < factor.effective_day())
                                && factor.source_factor() > 0, "Invalid QMT adjustment event");
                            cumulative *= factor.source_factor();
                            requireSource(std::isfinite(cumulative) && cumulative > 0, "Invalid cumulative adjustment");
                            values.days.push_back(factor.effective_day());
                            values.values.push_back(cumulative);
                        }
                    });
            }
            for (size_t i = 0; i < names.size(); ++i)
            {
                auto& v = result[i];
                requireSource(v.days.size() <= UINT32_MAX, "WT factor count overflow");
                cb(obj, names[i].c_str(), v.days.data(), v.values.data(), static_cast<uint32_t>(v.days.size()));
            }
            return true;
        }
        catch (const std::exception& e) { log_(e.what()); return false; }
    }

    bool ticks(void* obj, const char* code, uint32_t day, ReadTicks cb) override
    {
        try
        {
            requireSource(code && cb, "Missing history tick callback or security");
            const auto start = dayStart(day);
            auto id = stockCode(code);
            pb::QueryTicksRequest request;
            *request.mutable_query() = query(id, start, start + 86400000);
            std::vector<wtp::WTSTickStruct> rows;
            int64_t previous = -1;
            readPages<pb::TickPage>(*request.mutable_query(), config_.timeout,
                [&](auto& ctx, auto& page) { return stub_->QueryTicks(&ctx, request, &page); },
                [&](const auto& page) {
                    for (const auto& tick : page.ticks())
                    {
                        requireSource(tick.instrument().stock_code() == id && tick.trading_day() == day
                            && tick.time_ms() >= page.info().scanned().start_ms() && tick.time_ms() < page.info().scanned().end_ms()
                            && tick.time_ms() >= previous, "Invalid history tick identity, date or ordering");
                        previous = tick.time_ms();
                        auto out = toWtTick(tick);
                        auto volume = rows.empty() ? 0 : rows.back().total_volume;
                        auto money = rows.empty() ? 0 : rows.back().total_turnover;
                        requireSource(out.total_volume >= volume && out.total_turnover >= money, "Historical tick counters regressed");
                        out.volume = out.total_volume - volume;
                        out.turn_over = out.total_turnover - money;
                        rows.push_back(out);
                    }
                });
            // 成功的空 Tick 页和查询失败分别交付，回放器只在前者允许模拟。
            if (rows.empty()) return true;
            requireSource(rows.size() <= UINT32_MAX, "WT tick count overflow");
            cb(obj, rows.data(), static_cast<uint32_t>(rows.size()));
            return true;
        }
        catch (const std::exception& e) { log_(e.what()); return false; }
    }
private:
    ConnectionConfig config_;  // 每次查询共享服务地址、证书及一次完整分页的截止。
    std::unique_ptr<pb::HistoryService::Stub> stub_;  // gRPC 线程安全客户端。
    int64_t start_, end_;  // 实例指定历史窗口，UTC 毫秒左闭右开。
    Log log_;  // Porter 提供的错误日志回调。
    std::vector<std::string> symbols_;  // 全市场因子枚举在实例中选用的证券范围。
    bool download_ = false;  // 显式允许 Proxy 补齐终端缓存。
};
}

std::shared_ptr<PorterHistory> PorterHistory::connect(wtp::WTSVariant* cfg, Log log)
{
    return std::make_shared<GrpcHistory>(cfg, log);
}
}
