#include "TradeOwner.h"
#include "TradeState.h"
#include "TradeProjection.h"
#include "../common/StreamWatchdog.h"
#include "../sdk/Connection.h"
#include "../../Includes/WTSError.hpp"
#include "../../Includes/WTSVariant.hpp"
#include "qmt/proxy/v1/accounts.grpc.pb.h"
#include "qmt/proxy/v1/reference.grpc.pb.h"
#include "qmt/proxy/v1/orders.grpc.pb.h"
#include "qmt/proxy/v1/reports.grpc.pb.h"
#include <grpcpp/grpcpp.h>
#include <algorithm>
#include <array>
#include <atomic>
#include <map>
#include <set>

namespace guanheng::qmt
{
class LiveTrader;
namespace
{
// 仅受管宿主携带 process_generation。按运行号查询本 DLL 中的实际实例，
// 不会误读上一次启动残留的 ready 标记。
std::mutex managedMutex;
std::map<std::string, LiveTrader*> managed;
enum class HostStatus : int { Active = 0, RestartRequired = -2, TradingDayChanged = -3 };

void checkRpc(const grpc::Status& status)
{
    if (!status.ok())
        throw std::runtime_error("QMT RPC failed (" + std::to_string(status.error_code()) + "): " + status.error_message());
}

template<class T> std::string serialize(const T& data)
{
    std::string bytes;
    requireSource(data.SerializeToString(&bytes), "cannot serialize trading state");
    return bytes;
}

int64_t utcMs(std::chrono::system_clock::time_point time)
{
    return std::chrono::duration_cast<std::chrono::milliseconds>(time.time_since_epoch()).count();
}
}

class LiveTrader final : public wtp::ITraderApi
{
public:
    ~LiveTrader() override
    {
        {
            std::lock_guard<std::mutex> lock(managedMutex);
            auto it = managed.find(runId_);
            if (it != managed.end() && it->second == this) managed.erase(it);
        }
        release();
    }

    int channelState() const
    {
        if (stopping_) return static_cast<int>(HostStatus::RestartRequired);
        const auto state = hostStatus_.load();
        if (state != HostStatus::Active) return static_cast<int>(state);
        return reportsHealthy_ ? publishedDay_.load() : 0;
    }
    void registerSpi(wtp::ITraderSpi* spi) override
    {
        invoke([&] {
            // WtCore 在 release 前注销 SPI。任务队列先排空此前的回调，再使旧回报流失效。
            if (!spi)
            {
                logged_ = false;
                connected_ = false;
                setReportSession(false);
            }
            spi_ = spi;
        });
    }

    bool init(wtp::WTSVariant* settings) override
    {
        return invoke([&] {
            requireSource(!accounts_ && settings && settings->get("proxy"), "missing or duplicate QMT configuration");
            auto proxy = settings->get("proxy");
            config_ = ConnectionConfig::fromVariant(proxy);
            auto client = loadClientId(std::filesystem::u8path(proxy->getString("client_id_file")));
            binding_ = settings->getString("binding_id");
            requireSource(!binding_.empty(), "missing QMT account binding");
            auto opt = settings->get("writes_enabled");
            auto flag = settings->getString("writes_enabled");
            requireSource(!opt || flag == "true" || flag == "false", "writes_enabled must be a boolean");
            writesEnabled_ = opt && flag == "true";
            keepMarketOnDayChange_ = settings->getBoolean("keep_market_on_day_change");
            channel_ = openChannel(config_);
            runtime_ = wire::ReferenceDataService::NewStub(channel_);
            runId_ = settings->getString("run_id");
            process_ = settings->getString("process_generation");
            bool managedRun = !process_.empty();
            auto confirmed = settings->get("expected");
            requireSource(!writesEnabled_ || (confirmed && !runId_.empty()), "missing confirmed trading target");
            if (confirmed)
            {
                expected_.set_source_id(confirmed->getString("source_id"));
                expected_.set_binding_id(confirmed->getString("binding_id"));
                expected_.set_route_epoch(confirmed->getUInt64("route_epoch"));
                expected_.set_active_trade_route(confirmed->getString("active_trade_route"));
                expected_.set_paper_ledger_generation(confirmed->getString("paper_ledger_generation"));
                requireSource(!expected_.source_id().empty(), "empty confirmed trading source");
            }
            verifyRuntime();
            db_ = std::make_unique<TradeState>(std::filesystem::u8path(settings->getString("state_db")),
                                               client,config_.endpoint,serialize(expected_));
            accounts_ = wire::AccountQueryService::NewStub(channel_);
            orders_ = wire::OrderService::NewStub(channel_);
            reports_ = wire::TradeReportService::NewStub(channel_);
            reader_ = std::thread([this] { readReports(); });
            if (managedRun)
            {
                std::lock_guard<std::mutex> lock(managedMutex);
                requireSource(!runId_.empty() && managed.emplace(runId_, this).second, "duplicate or missing run id");
            }
        }) == 0;
    }

    void connect() override
    {
        // 原版 WT 的 TraderAdapter 在 connect 返回时才写入登录中状态。
        // 在属主线程完成握手和回调，避免同步登录把已就绪状态提前交给宿主。
        try {
            owner_.post([this] {
                invoke([&] {
                    requireSource(spi_ && accounts_, "trader not initialized");
                    if (connected_ || baselinePublished_ || stopping_) return;
                    connected_ = channel_->WaitForConnected(deadline());
                    if (!connected_) hostStatus_ = HostStatus::RestartRequired;
                    spi_->handleEvent(wtp::WTE_Connect, connected_ ? 0 : -1);
                });
            });
        }
        catch (const std::runtime_error&) {
            // 与停止并发时队列已关闭，SPI 不再接收建连通知。
        }
    }

    int login(const char*, const char*, const char*) override
    {
        return invoke([&] {
            requireSource(connected_ && !logged_ && !baselinePublished_, "trader session not ready for login");
            setReportSession(true);
        });
    }

    int logout() override
    {
        return invoke([&] {
            requireSource(logged_, "trader not logged in");
            logged_ = false;
            setReportSession(false);
            spi_->onLogout();
        });
    }

    void disconnect() override
    {
        invoke([&] {
            if (!connected_) return;
            logged_ = false;
            connected_ = false;
            setReportSession(false);
            spi_->handleEvent(wtp::WTE_Close,0);
        });
    }

    bool isConnected() override { return connected_; }

    void release() override
    {
        {
            std::lock_guard<std::mutex> lock(readerMutex_);
            stopping_ = true;
            if (active_) active_->TryCancel();
            wake_.notify_all();
        }
        // SPI 可以在回报回调中请求停机。该回调必须先返回，等待它的读线程才能退出。
        if (owner_.isCurrent()) return;
        std::lock_guard<std::mutex> draining(drainMutex_);
        if (released_.exchange(true)) return;
        if (reader_.joinable()) reader_.join();
        disconnect();
        // 标准宿主在 release 后可能继续持有 API 对象，立即释放会话、账户库及订阅资源。
        invoke([&] {
            reports_.reset();
            orders_.reset();
            accounts_.reset();
            runtime_.reset();
            channel_.reset();
            db_.reset();
            spi_ = nullptr;
        });
        owner_.stop();
    }

    int queryAccount() override
    {
        return query([&](wtp::WTSArray* out) {
            auto b = getAccount();
            requireSource(b.has_total_assets() && b.has_available_cash(), "account observation missing total or available funds");
            WtRef<wtp::WTSAccountInfo> row(new RetainedValue<wtp::WTSAccountInfo>());
            row->setMargin(0);
            row->setBalance(money(b.total_assets()));
            row->setAvailable(money(b.available_cash()));
            row->setCurrency("CNY");
            out->append(row.get());
        }, &wtp::ITraderSpi::onRspAccount, 1);
    }

    int querySettlement(uint32_t) override { return -1; } // 现金账户 SDK 没有结算单 RPC。

    int queryPositions() override
    {
        return query([&](wtp::WTSArray* out) {
            pages<wire::PositionPage>(&wire::AccountQueryService::Stub::ListPositions,
                [&](const auto& page) { for (const auto& src : page.positions()) out->append(projectPosition(*spi_,src).get()); });
        }, &wtp::ITraderSpi::onRspPosition, 2);
    }

    int queryOrders() override
    {
        return query([&](wtp::WTSArray* out) {
            decltype(observedOrders_) observed;
            pages<wire::OrderPage>(&wire::AccountQueryService::Stub::ListOrders,
                [&](const auto& page) {
                    for (const auto& src : page.orders())
                    {
                        auto owner = orderOwner(page.info().observation().trading_day(),src.instrument(),src.broker_order_id());
                        out->append(projectOrder(*spi_,src,owner).get());
                        if (owner.entrust.empty())
                            unattributed_.emplace(src.instrument().stock_code(),src.broker_order_id());
                        observed[{src.instrument().stock_code(),src.broker_order_id()}] = src;
                    }
                });
            for (auto& row : observed) observedOrders_[row.first] = std::move(row.second);
        }, &wtp::ITraderSpi::onRspOrders, 4);
    }

    int queryTrades() override
    {
        return query([&](wtp::WTSArray* out) {
            decltype(seenFills_) observed;
            pages<wire::FillPage>(&wire::AccountQueryService::Stub::ListFills,
                [&](const auto& page) {
                    auto day = page.info().observation().trading_day();
                    for (const auto& src : page.fills())
                    {
                        auto owner = orderOwner(day,src.instrument(),src.broker_order_id());
                        out->append(projectFill(*spi_,src,owner,day).get());
                        if (owner.entrust.empty())
                            unattributed_.emplace(src.instrument().stock_code(),src.broker_order_id());
                        observed.emplace(src.instrument().stock_code(),src.execution_id());
                    }
                });
            seenFills_.merge(observed);
        }, &wtp::ITraderSpi::onRspTrades, 8);
    }

    bool makeEntrustID(char* output, int length) override
    {
        return invoke([&] {
            requireSource(logged_ && writesEnabled_ && output && length >= 37, "entrust ID unavailable");
            auto id = newUuid();
            std::copy_n(id.c_str(),37,output);
        }) == 0;
    }

    int orderInsert(wtp::WTSEntrust* order) override
    {
        if (!order) return -1;
        bool notCalled = false;
        std::string reason;
        const int result = invoke([&] {
            requireSource(spi_, "missing trader SPI");
            notCalled = true;
            requireSource(!stopping_ && logged_ && writesEnabled_, "QMT trading writes disabled");
            requireSource(order->getBusinessType() == wtp::BT_CASH && order->getPriceType() == wtp::WPT_LIMITPRICE &&
                order->getOrderFlag() == wtp::WOF_NOR, "only ordinary cash limit orders supported");
            auto direction = order->getDirection();
            auto offset = order->getOffsetType();
            requireSource(order->isNet() || (direction == wtp::WDT_LONG &&
                (offset == wtp::WOT_OPEN || offset == wtp::WOT_CLOSE || offset == wtp::WOT_CLOSETODAY ||
                 offset == wtp::WOT_CLOSEYESTERDAY)), "unsupported cash direction");
            bool buy = order->isNet() ? order->isBuy() : (offset == wtp::WOT_OPEN);
            double qty = order->getVolume();
            requireSource(std::floor(qty) == qty && qty >= 1 && qty < 9007199254740992.0, "invalid cash quantity");
            wire::PlaceLimitOrderRequest request;
            request.set_client_order_id(order->getEntrustID());
            requireSource(canonicalUuid(request.client_order_id()), "expected WT assigned entrust UUID");
            wtText(order->getUserTag(),false);
            if (*order->getUserTag()) request.set_client_tag(order->getUserTag());
            request.set_side(buy ? wire::SIDE_BUY : wire::SIDE_SELL);
            request.set_quantity(static_cast<uint64_t>(qty));
            request.set_limit_price(positivePrice(order->getPrice()));
            request.mutable_instrument()->set_stock_code(qmtCode(order->getExchg(),order->getCode()));
            if (issue("place",request.client_order_id(),request,&wire::OrderService::Stub::PlaceLimitOrder,&notCalled))
                spi_->onRspEntrust(order,nullptr);
        }, &reason);
        if (result == 0 || !notCalled) return result;
        WtRef<wtp::WTSEntrust> row(wtp::WTSEntrust::create(order->getCode(),order->getVolume(),order->getPrice(),
                                                         order->getExchg(),order->getBusinessType()));
        row->setContractInfo(order->getContractInfo());
        row->setEntrustID(order->getEntrustID());
        row->setUserTag(order->getUserTag());
        row->setDirection(order->getDirection());
        row->setOffsetType(order->getOffsetType());
        row->setPriceType(order->getPriceType());
        row->setOrderFlag(order->getOrderFlag());
        if (order->isNet()) row->setNetDirection(order->isBuy());
        try { postFailure(std::move(row),reason); }
        catch (const std::runtime_error&) { return -1; }
        return 0;
    }

    int orderAction(wtp::WTSEntrustAction* action) override
    {
        return invoke([&] {
            requireSource(!stopping_ && logged_ && writesEnabled_, "QMT trading writes disabled");
            requireSource(action && action->getBusinessType() == wtp::BT_CASH && action->getActionFlag() == wtp::WAF_CANCEL,
                          "only cancellation supported");
            std::string entrust = action->getEntrustID();
            wtText(action->getOrderID());
            auto original = db_->select("SELECT body FROM commands WHERE kind=? AND business_id=?", {"place",entrust});
            wire::PlaceLimitOrderRequest place;
            requireSource(original && place.ParseFromString(*original), "cannot identify original WT order");
            requireSource(place.instrument().stock_code() == qmtCode(action->getExchg(), action->getCode()), "original instrument mismatch");
            auto linked = db_->select("SELECT command FROM broker_links WHERE day=? AND symbol=? AND broker=?",
                                      {std::to_string(day_),place.instrument().stock_code(),action->getOrderID()});
            requireSource(linked == place.key().command_id(), "cancellation needs a verified broker order link");
            wire::CancelOrderRequest request;
            request.set_original_command_id(place.key().command_id());
            request.set_broker_order_id(action->getOrderID());
            issue("cancel",place.key().command_id(),request,&wire::OrderService::Stub::CancelOrder);
        });
    }

private:
    void postFailure(WtRef<wtp::WTSEntrust> row, const std::string& reason)
    {
        owner_.post([this, row=std::shared_ptr<wtp::WTSEntrust>(std::move(row)), reason] {
            WtRef<wtp::WTSError> error(wtp::WTSError::create(wtp::WEC_ORDERINSERT,reason.c_str()));
            if (spi_) spi_->onRspEntrust(row.get(),error.get());
        });
    }

    template<class F> int invoke(F action, std::string* reason = nullptr)
    {
        try {
            return owner_.call([&] {
                try { action(); return 0; }
                catch (const std::exception& ex) {
                    if (reason) *reason = ex.what();
                    if (spi_) spi_->handleTraderLog(wtp::LL_ERROR,ex.what());
                    return -1;
                }
            });
        }
        catch (...) { return -1; }
    }

    std::chrono::system_clock::time_point deadline() const { return std::chrono::system_clock::now() + config_.timeout; }

    void verifyRuntime()
    {
        grpc::ClientContext ctx;
        ctx.set_deadline(deadline());
        wire::RuntimeInfo info;
        checkRpc(runtime_->GetRuntimeInfo(&ctx,wire::RuntimeInfoRequest{},&info));
        const auto& account = info.account();
        if (!process_.empty() && !info.process_generation().empty() && process_ != info.process_generation())
        {
            requireFreshHost("QMT Proxy restarted; reopen WT to reconcile all four account snapshots");
            throw std::runtime_error("QMT Proxy generation changed");
        }
        requireSource(info.api_version() == 2 && info.role() == "business" && info.has_account() &&
                      info.agent_ready() &&
                      std::find(info.capabilities().begin(), info.capabilities().end(), "bound_commands") != info.capabilities().end() &&
                      account.route_committed() && (!writesEnabled_ || account.writes_enabled()) &&
                      !info.source_id().empty() && !info.process_generation().empty() &&
                      account.binding_id() == binding_ && account.route_epoch() > 0 &&
                      ((account.active_trade_route() == "qmt_counter" && account.paper_ledger_generation().empty()) ||
                       (account.active_trade_route() == "local_paper" && !account.paper_ledger_generation().empty())),
                      "QMT trading route unavailable");
        wire::TradeIdentity actual;
        actual.set_source_id(info.source_id());
        actual.set_binding_id(binding_);
        actual.set_active_trade_route(account.active_trade_route());
        actual.set_route_epoch(account.route_epoch());
        actual.set_paper_ledger_generation(account.paper_ledger_generation());
        if (expected_.source_id().empty() && !writesEnabled_) expected_ = actual;
        if (serialize(expected_) != serialize(actual))
        {
            requireFreshHost("QMT trading identity changed; confirm a new session");
            throw std::runtime_error("QMT trading identity changed");
        }
        process_ = info.process_generation();
    }

    void checkObservation(const wire::AccountObservation& observation, bool discoverDay = false)
    {
        requireSource(observation.binding_id() == binding_ && observation.source_id() == expected_.source_id() &&
            observation.route_epoch() == expected_.route_epoch() && observation.process_generation() == process_ &&
            observation.active_trade_route() == expected_.active_trade_route() &&
            observation.paper_ledger_generation() == expected_.paper_ledger_generation() &&
            observation.trading_day() >= 19900101 && (!logged_ || discoverDay || day_ == observation.trading_day()) &&
            observation.observed_at_ms() > 0, "invalid account observation");
    }

    wire::AccountBalance getAccount(bool discoverDay = false)
    {
        grpc::ClientContext ctx;
        ctx.set_deadline(deadline());
        wire::AccountRequest request;
        request.set_binding_id(binding_);
        wire::AccountBalance response;
        checkRpc(accounts_->GetAccount(&ctx,request,&response));
        checkObservation(response.observation(), discoverDay);
        return response;
    }

    // 原版 WT 会累加委托统计，只能交付一次初始快照。先收齐四项再触发嵌套回调，
    // 任何暂时错误都在插件内重试，避免向 WT 交付半套数据。
    void publishInitialBaseline()
    {
        day_ = getAccount(true).observation().trading_day();
        observedOrders_.clear();
        seenFills_.clear();
        unattributed_.clear();
        reconcile();
        collecting_ = true;
        logged_ = true;
        const bool complete = queryPositions() == 0 && queryOrders() == 0 &&
            queryTrades() == 0 && queryAccount() == 0;
        collecting_ = false;
        if (!complete || !connected_ || stopping_)
        {
            for (auto& rows : staged_) rows.reset();
            logged_ = false;
            throw std::runtime_error("incomplete QMT account snapshot; retrying before WT login");
        }

        baselinePublished_ = true;
        spi_->onLoginResult(true,"",day_);
        publishedDay_ = static_cast<int>(day_);
        for (auto& rows : staged_) rows.reset();
    }

    // 原版 WT 没有整套替换回调。让旧通道退出，交由新进程按持久身份重新对账。
    void requireFreshHost(const char* reason, HostStatus state = HostStatus::RestartRequired)
    {
        hostStatus_ = state;
        if (spi_) spi_->handleTraderLog(wtp::LL_ERROR,reason);
        disconnect();
    }

    void onTradingDayChanged()
    {
        requireFreshHost("QMT trading day changed; restart WT to load the new account snapshot",
                         keepMarketOnDayChange_ ? HostStatus::TradingDayChanged : HostStatus::RestartRequired);
    }

    template<class Read, class Callback> int query(Read read, Callback cb, unsigned bit)
    {
        return invoke([&] {
            requireSource(logged_, "account query requires login");
            auto& staged = staged_[bit == 1 ? 0 : bit == 2 ? 1 : bit == 4 ? 2 : 3];
            if (!collecting_ && staged)
            {
                auto rows = std::move(staged);
                (spi_->*cb)(rows.get());
                return;
            }
            WtRef<wtp::WTSArray> rows(wtp::WTSArray::create());
            read(rows.get());
            if (collecting_)
                staged = std::move(rows);
            else
                (spi_->*cb)(rows.get());
        });
    }

    template<class Page, class Method, class Consume> void pages(Method method, Consume consume)
    {
        auto limit = deadline();
        std::set<std::string> seen;
        wire::AccountListRequest request;
        request.set_binding_id(binding_);
        std::string observation;
        do
        {
            grpc::ClientContext ctx;
            ctx.set_deadline(limit);
            Page page;
            checkRpc((accounts_.get()->*method)(&ctx,request,&page));
            auto current = serialize(page.info().observation());
            checkObservation(page.info().observation());
            if (observation.empty()) observation = current;
            requireSource(observation == current, "account observation changed across pages");
            consume(page);
            request.set_page_token(page.info().next_page_token());
            requireSource(seen.insert(request.page_token()).second, "account page token repeated");
        } while (!request.page_token().empty());
    }

    void writable()
    {
        requireSource(baselinePublished_ && reportsHealthy_, "trade report stream has not caught up");
        // 流断开通知可能晚于下一笔命令。按原确认身份与进程代次复核授权。
        verifyRuntime();
        // 自上次券商观测跨过上海自然日时，第一笔新指令也须核验交易日，
        // 防止日切后的首条业务回报或心跳还未到达就按昨日基线派单。
        if (shanghaiTime(utcMs(std::chrono::system_clock::now())).date > day_)
        {
            auto day = getAccount(true).observation().trading_day();
            if (day > day_)
            {
                onTradingDayChanged();
                throw std::runtime_error("account trading day changed");
            }
            if (day < day_)
            {
                requireFreshHost("QMT account trading day regressed; restart WT to verify the account snapshot");
                throw std::runtime_error("account trading day regressed");
            }
        }
        reconcile();
        requireSource(db_->pending().empty() && reportsHealthy_ && !stopping_ && hostStatus_ == HostStatus::Active,
                      "previous command or report continuity needs reconciliation");
    }

    void recordReceipt(const wire::CommandKey& key, const wire::CommandReceipt& receipt, bool lookup)
    {
        requireSource(receipt.key().binding_id() == key.binding_id() && key.command_id() == receipt.key().command_id(),
                      "unexpected QMT command receipt");
        WtRef<wtp::WTSEntrust> row;
        if (lookup && spi_ && receipt.phase() == wire::COMMAND_PHASE_NOT_CALLED)
        {
            auto body = db_->select("SELECT body FROM commands JOIN command_runs ON command=id "
                                    "WHERE id=? AND kind=? AND pending=1 AND run=?", {key.command_id(),"place",runId_});
            if (body)
            {
                wire::PlaceLimitOrderRequest saved;
                requireSource(saved.ParseFromString(*body), "invalid saved placement");
                row = entrust(saved);
            }
        }
        if (receipt.phase()==wire::COMMAND_PHASE_NOT_CALLED ||
            (receipt.phase()==wire::COMMAND_PHASE_SDK_RETURNED && receipt.has_cancel_signal_sent() && !receipt.cancel_signal_sent()))
            // 确认未发撤单信号，保留此命令记录，同时允许 WT 下一次明确的撤单请求使用新身份。
            db_->exec("UPDATE commands SET pending=0,kind=CASE WHEN kind=? THEN ? ELSE kind END,"
                      "business_id=CASE WHEN kind=? THEN id ELSE business_id END WHERE id=?",
                      {"cancel","completed-cancel","cancel",key.command_id()});
        else if (receipt.phase() == wire::COMMAND_PHASE_SDK_RETURNED || receipt.terminal_order_observed())
            db_->exec("UPDATE commands SET pending=0 WHERE id=?", {key.command_id()});
        if (row) postFailure(std::move(row),"QMT placement not called");
    }

    WtRef<wtp::WTSEntrust> entrust(const wire::PlaceLimitOrderRequest& order)
    {
        auto code = order.instrument().stock_code().substr(0,6);
        auto ex = exchangeOf(order.instrument());
        WtRef<wtp::WTSEntrust> row(wtp::WTSEntrust::create(code.c_str(),wtQuantity(order.quantity()),money(order.limit_price()),ex.c_str()));
        row->setContractInfo(contract(*spi_,order.instrument()));
        row->setDirection(wtp::WDT_LONG);
        row->setOffsetType(isBuy(order.side()) ? wtp::WOT_OPEN : wtp::WOT_CLOSE);
        row->setEntrustID(order.client_order_id().c_str());
        row->setUserTag(order.client_tag().c_str());
        row->setPriceType(wtp::WPT_LIMITPRICE);
        return row;
    }

    bool lookupPending(const std::string& id, std::chrono::system_clock::time_point until)
    {
        wire::CommandKey key;
        key.set_binding_id(binding_);
        key.set_command_id(id);
        *key.mutable_expected() = expected_;
        grpc::ClientContext ctx;
        ctx.set_deadline(until);
        wire::CommandReceipt receipt;
        auto status = orders_->GetCommand(&ctx,key,&receipt);
        if (status.ok()) recordReceipt(key,receipt,true);
        return status.ok() && receipt.phase() == wire::COMMAND_PHASE_OUTCOME_UNKNOWN && !receipt.terminal_order_observed();
    }

    void reconcile()
    {
        std::vector<std::string> unknown;
        for (const auto& id : db_->pending())
            if (lookupPending(id,deadline())) unknown.push_back(id);
        if (!unknown.empty())
        {
            // Proxy 在完整 ORDER 查询内核对未决命令；不重复交付给 WT 的统计回调。
            pages<wire::OrderPage>(&wire::AccountQueryService::Stub::ListOrders, [](const auto&) {});
            for (const auto& id : unknown) lookupPending(id,deadline());
        }
    }

    void reconcileOnHeartbeat()
    {
        if (!writesEnabled_) return;
        try
        {
            // 每次心跳只读一条原命令收据，避免账户分页和积压命令阻塞回报流。
            auto id = db_->select("SELECT id FROM commands WHERE pending=1 AND id>? ORDER BY id LIMIT 1", {lastHeartbeatLookup_});
            if (!id) id = db_->select("SELECT id FROM commands WHERE pending=1 ORDER BY id LIMIT 1");
            if (!id) return;
            lastHeartbeatLookup_ = *id;
            auto budget = std::min(config_.timeout, config_.stream_idle_timeout / 2);
            lookupPending(*id,std::chrono::system_clock::now() + budget);
        }
        catch (const std::exception& ex)
        {
            if (spi_) spi_->handleTraderLog(wtp::LL_WARN, ex.what());
        }
    }

    template<class Request, class Method> bool issue(const std::string& kind, const std::string& businessId, Request& request, Method method, bool* notCalled = nullptr)
    {
        auto existing = db_->select("SELECT body FROM commands WHERE kind=? AND business_id=?", {kind,businessId});
        request.mutable_key()->set_binding_id(binding_);
        *request.mutable_key()->mutable_expected() = expected_;
        wire::CommandReceipt receipt;
        grpc::ClientContext ctx;
        ctx.set_deadline(deadline());
        if (existing)
        {
            if (notCalled) *notCalled = false;
            Request saved;
            requireSource(saved.ParseFromString(*existing), "invalid saved command");
            requireSource(serialize(saved.key().expected()) == serialize(expected_), "saved command target changed");
            *request.mutable_key() = saved.key();
            request.set_expires_at_ms(saved.expires_at_ms());
            requireSource(serialize(request) == *existing, "same business id used with different arguments");
            requireSource(!db_->select("SELECT id FROM commands WHERE id=? AND pending=-1",{request.key().command_id()}),
                          "QMT rejected this command before dispatch");
            if (!orders_->GetCommand(&ctx,request.key(),&receipt).ok())
            {
                spi_->handleTraderLog(wtp::LL_ERROR,"QMT original command lookup unavailable; no redispatch");
                return false;
            }
        }
        else
        {
            writable();
            ctx.set_deadline(deadline());
            request.mutable_key()->set_command_id(newUuid());
            request.set_expires_at_ms(utcMs(ctx.deadline()));
            db_->recordCommand(request.key().command_id(),kind,businessId,serialize(request),runId_);
            if (notCalled) *notCalled = false;
            auto status = (orders_.get()->*method)(&ctx,request,&receipt);
            if (!status.ok())
            {
                // Proxy 在取得命令记录或进入 SHM 后以 CommandReceipt 表达结果。
                // 这里的业务准入拒绝发生于该笔首次派发之前，保留本地失败记录。
                if (status.error_code()==grpc::StatusCode::FAILED_PRECONDITION ||
                    status.error_code()==grpc::StatusCode::INVALID_ARGUMENT ||
                    status.error_code()==grpc::StatusCode::PERMISSION_DENIED ||
                    status.error_code()==grpc::StatusCode::UNAUTHENTICATED)
                {
                    db_->exec("UPDATE commands SET pending=-1 WHERE id=?",{request.key().command_id()});
                    if (kind=="cancel")
                        db_->exec("UPDATE commands SET kind=?,business_id=id WHERE id=?",{"completed-cancel",request.key().command_id()});
                    if (notCalled) *notCalled = true;
                    checkRpc(status);
                }
                // 请求可能已到达 Proxy，沿同一身份核查；保留未决记录直到有明确收据。
                grpc::ClientContext lookup;
                lookup.set_deadline(deadline());
                if (!orders_->GetCommand(&lookup,request.key(),&receipt).ok())
                {
                    // WT 保留本地委托归属；不能把未知结果回报成拒单，也不能授权下一笔重发。
                    spi_->handleTraderLog(wtp::LL_ERROR,"QMT command outcome unknown; writes gated on original command lookup");
                    return false;
                }
            }
        }
        recordReceipt(request.key(),receipt,existing.has_value());
        if (notCalled && receipt.phase() == wire::COMMAND_PHASE_NOT_CALLED)
        {
            // 原委托由 recordReceipt 在首次核销时异步报错，重复查询也无需再次回报。
            if (existing) return false;
            *notCalled = true;
        }
        requireSource(receipt.phase() != wire::COMMAND_PHASE_NOT_CALLED && receipt.phase() != wire::COMMAND_PHASE_UNSPECIFIED &&
                      (!receipt.has_cancel_signal_sent() || receipt.cancel_signal_sent()), "QMT command or cancel signal not admitted");
        return receipt.phase() == wire::COMMAND_PHASE_SDK_RETURNED;
    }

    OrderOwner orderOwner(uint32_t day, const wire::Instrument& instrument, const std::string& broker)
    {
        auto body = db_->select("SELECT c.body FROM commands c JOIN broker_links b ON b.command=c.id "
                                "WHERE b.day=? AND b.symbol=? AND b.broker=? AND c.kind=?",
                                {std::to_string(day),instrument.stock_code(),broker,"place"});
        if (!body) return {};
        wire::PlaceLimitOrderRequest request;
        requireSource(request.ParseFromString(*body), "invalid saved order details");
        return {request.client_order_id(),request.client_tag()};
    }

    std::optional<wire::PlaceLimitOrderRequest> associated(const wire::TradeEvent& event)
    {
        std::optional<std::string> body;
        if (event.has_client_order_id())
            body = db_->select("SELECT body FROM commands WHERE kind=? AND business_id=?", {"place",event.client_order_id()});
        if (!body && event.has_command_id())
            body = db_->select("SELECT body FROM commands WHERE kind=? AND id=?", {"place",event.command_id()});
        if (!body) return {};
        wire::PlaceLimitOrderRequest order;
        requireSource(order.ParseFromString(*body) &&
                      (!event.has_command_id() || order.key().command_id() == event.command_id() || event.has_rejection()) &&
                      (!event.has_client_order_id() || order.client_order_id() == event.client_order_id()),
                      "trade event has conflicting client order identity");
        return order;
    }

    void apply(const wire::TradeEvent& event)
    {
        requireSource(!event.cursor().empty() && event.trading_day() >= 19900101, "invalid report identity");
        if (event.trading_day() > day_)
        {
            onTradingDayChanged();
            return;
        }
        auto order = associated(event);
        if (event.has_order() || event.has_fill())
        {
            const auto& symbol = event.has_order() ? event.order().instrument() : event.fill().instrument();
            const auto& broker = event.has_order() ? event.order().broker_order_id() : event.fill().broker_order_id();
            wtText(broker);
            if (order)
            {
                requireSource(order->instrument().stock_code() == symbol.stock_code() &&
                    order->side() == (event.has_order() ? event.order().side() : event.fill().side()), "broker association mismatch");
                auto day = std::to_string(event.trading_day());
                db_->exec("INSERT OR IGNORE INTO broker_links VALUES(?,?,?,?)",{day,symbol.stock_code(),broker,order->key().command_id()});
                requireSource(db_->select("SELECT command FROM broker_links WHERE day=? AND symbol=? AND broker=?",
                    {day,symbol.stock_code(),broker}) == order->key().command_id(), "broker order already linked elsewhere");
                // 已持久化归属。让新 WT 载入已核对身份，保留此次回报游标供重启重放。
                if (event.trading_day() == day_ && unattributed_.count({symbol.stock_code(),broker}))
                {
                    requireFreshHost("QMT order ownership recovered; restart WT to reload the attributed snapshot");
                    return;
                }
            }
            if (event.trading_day() == day_)
            {
                auto attribution = orderOwner(day_,symbol,broker);
                if (event.has_order())
                {
                    const auto& src = event.order();
                    auto key = std::make_pair(symbol.stock_code(),broker);
                    auto known = observedOrders_.find(key);
                    bool stale = known != observedOrders_.end() &&
                        (serialize(known->second) == serialize(src) ||
                         known->second.filled_quantity() > src.filled_quantity() ||
                         (terminal(known->second.status()) && !terminal(src.status())) ||
                         (src.status() == wire::ORDER_STATUS_PENDING && known->second.status() != src.status()));
                    if (!stale)
                    {
                        auto row = projectOrder(*spi_,src,attribution);
                        spi_->onPushOrder(row.get());
                        observedOrders_[key] = src;
                    }
                }
                else
                {
                    auto key = std::make_pair(symbol.stock_code(),event.fill().execution_id());
                    if (!seenFills_.count(key))
                    {
                        auto row = projectFill(*spi_,event.fill(),attribution,day_);
                        spi_->onPushTrade(row.get());
                        seenFills_.insert(key);
                    }
                }
            }
        }
        else if (event.has_rejection())
        {
            const auto& rejected = event.rejection();
            auto message = rejected.reason_code();
            WtRef<wtp::WTSError> error(wtp::WTSError::create(
                rejected.operation() == wire::Rejection::OPERATION_PLACE ? wtp::WEC_ORDERINSERT : wtp::WEC_ORDERCANCEL,message.c_str()));
            if (event.trading_day() == day_ && order && rejected.operation() == wire::Rejection::OPERATION_PLACE)
            {
                auto row = entrust(*order);
                spi_->onRspEntrust(row.get(),error.get());
            }
            else if (event.trading_day() == day_)
                spi_->onTraderError(error.get());
        }
        else throw std::invalid_argument("unknown trade report variant");
        // WT 回调已经返回；消费位置与券商事实互不覆盖。
        db_->exec("INSERT OR REPLACE INTO progress VALUES(1,?)",{event.cursor()});
    }

    static bool terminal(wire::OrderStatus state)
    {
        return state == wire::ORDER_STATUS_FILLED || state == wire::ORDER_STATUS_CANCELED || state == wire::ORDER_STATUS_REJECTED;
    }

    void setReportSession(bool live)
    {
        std::lock_guard<std::mutex> lock(readerMutex_);
        readingEnabled_ = live;
        if (!live && baselinePublished_ && hostStatus_ == HostStatus::Active)
            hostStatus_ = HostStatus::RestartRequired;
        ++generation_;
        reportsHealthy_ = false;
        if (active_) active_->TryCancel();
        wake_.notify_all();
    }

    void readReports()
    {
        for (;;)
        {
            uint64_t session;
            {
                std::unique_lock<std::mutex> lock(readerMutex_);
                wake_.wait(lock, [&] { return stopping_ || readingEnabled_; });
                if (stopping_) return;
                session = generation_;
            }
            grpc::ClientContext ctx;
            try
            {
                wire::WatchTradeReportsRequest request;
                request.set_binding_id(binding_);
                auto cursor = owner_.call([&]() -> std::optional<std::string> {
                    if (session != generation_ || stopping_) return {};
                    verifyRuntime();
                    *request.mutable_expected() = expected_;
                    if (!logged_) publishInitialBaseline();
                    return db_->select("SELECT cursor FROM progress WHERE id=1");
                });
                if (cursor) request.set_after_cursor(*cursor);
                else request.set_initial(wire::REPLAY_START_EARLIEST_RETAINED);
                StreamWatchdog watchdog(ctx,config_.stream_idle_timeout);
                {
                    std::lock_guard<std::mutex> lock(readerMutex_);
                    if (stopping_ || session != generation_) continue;
                    active_ = &ctx;
                }
                auto stream = reports_->WatchTradeReports(&ctx,request);
                wire::TradeFrame frame;
                while (stream->Read(&frame))
                {
                    watchdog.progress();
                    if (session != generation_ || stopping_) break;
                    owner_.call([&] {
                        if (!logged_ || session != generation_ || stopping_) return;
                        if (frame.has_event()) apply(frame.event());
                        else
                        {
                            requireSource(frame.has_heartbeat(), "empty report frame");
                            if (shanghaiTime(frame.heartbeat().proxy_time_ms()).date > day_)
                            {
                                auto day = getAccount(true).observation().trading_day();
                                requireSource(day >= day_, "account trading day regressed");
                                if (day != day_)
                                {
                                    onTradingDayChanged();
                                    return;
                                }
                            }
                            // 只有 Proxy 已追平来源且客户端已消费全部排队回报时才有心跳。
                            reportsHealthy_ = true;
                            reconcileOnHeartbeat();
                        }
                    });
                }
                reportsHealthy_ = false;
                auto status = stream->Finish();
                if (status.error_code() == grpc::StatusCode::OUT_OF_RANGE)
                {
                    // WT 原生账户查询会累计部分统计；缺口后终止旧会话，由新宿主重查四项事实。
                    owner_.call([&] {
                        if (!logged_ || session != generation_ || stopping_) return;
                        db_->exec("DELETE FROM progress WHERE id=1");
                        requireFreshHost("QMT report gap; restart WT and reconcile account snapshots");
                    });
                }
                else if (status.error_code() != grpc::StatusCode::DEADLINE_EXCEEDED &&
                    status.error_code() != grpc::StatusCode::CANCELLED)
                    checkRpc(status);
            }
            catch (const std::exception& ex)
            {
                reportsHealthy_ = false;
                invoke([&] { if (session == generation_ && spi_) spi_->handleTraderLog(wtp::LL_ERROR,ex.what()); });
            }
            {
                std::unique_lock<std::mutex> lock(readerMutex_);
                active_ = nullptr;
                reportsHealthy_ = false;
                wake_.wait_for(lock,std::chrono::seconds(1),[&] { return stopping_ || session != generation_; });
            }
        }
    }

    TradeOwner owner_;                                   // WT 及回报消费的串行属主。
    wtp::ITraderSpi* spi_ = nullptr;                      // WT 在 release 前提供的回调对象。
    ConnectionConfig config_{};                           // mTLS 与绝对 RPC 预算。
    wire::TradeIdentity expected_;
    std::unique_ptr<wire::ReferenceDataService::Stub> runtime_;
    std::string process_, runId_;
    std::string lastHeartbeatLookup_;
    std::string binding_;                                // 部署授权的账户绑定标识。
    std::unique_ptr<TradeState> db_;                      // 受管本地委托身份、回报游标。
    std::shared_ptr<grpc::Channel> channel_;              // 同一账户实例的认证通道。
    std::unique_ptr<wire::AccountQueryService::Stub> accounts_; // 资金、持仓、委托、成交。
    std::unique_ptr<wire::OrderService::Stub> orders_;          // 提交、撤单和原命令核查。
    std::unique_ptr<wire::TradeReportService::Stub> reports_;   // 独立回报流。
    bool writesEnabled_ = false, logged_ = false;          // 配置写入授权和已登录状态。
    bool keepMarketOnDayChange_ = false;
    bool collecting_ = false;                             // 初始查询只暂存完整响应，等待 WT 的嵌套回调。
    bool baselinePublished_ = false;                      // 此插件实例已向原版 WT 交付唯一一轮基线。
    std::atomic<int> publishedDay_{0};                   // 四项基线交付完成后才发布券商交易日。
    // -3 与 -2 一样隔离交易通道。受管 CTA 可在 -3 状态保持行情与策略进程运行。
    std::atomic<HostStatus> hostStatus_{HostStatus::Active};
    std::set<std::pair<std::string,std::string>> unattributed_; // 此次快照内交给 WT 时尚无本地归属的证券/券商单。
    std::array<WtRef<wtp::WTSArray>, 4> staged_;            // 顺序为资金、持仓、委托、成交，交付后释放。
    uint32_t day_ = 0;                                    // 由资金观测核验的券商交易日。
    std::set<std::pair<std::string,std::string>> seenFills_; // 本次登录已查到或交付的当日成交。
    std::map<std::pair<std::string,std::string>,wire::OrderUpdate> observedOrders_; // 查询和推送共享的最新委托投影。
    std::atomic<bool> connected_{false}, released_{false}, stopping_{false}, reportsHealthy_{false}; // 会话、排空和回报状态。
    std::thread reader_;                                  // 只复制回报值，WT 回调在属主。
    std::atomic<uint64_t> generation_{0};                  // 登录/退出后丢弃早先流的回调。
    std::mutex drainMutex_;                                // 只由外部调用方执行并发 release 排空。
    std::mutex readerMutex_;                               // 保护当前流指针及唤醒条件。
    std::condition_variable wake_;                         // 开始读取、登出和停机唤醒。
    bool readingEnabled_ = false;                          // 已发布的回报订阅意图。
    grpc::ClientContext* active_ = nullptr;                 // 退出时取消当前读流。
};

wtp::ITraderApi* createLiveTrader() { return new LiveTrader(); }

// -1 未加载，-2 须重启，-3 换日后隔离账户通道，0 等待基线或流追平。
extern "C" EXPORT_FLAG int qmtChannelState(const char* run) noexcept
{
    try
    {
        // 停机排空时 SPI 仍可回调 Python，不允许查询反向等待 release。
        std::unique_lock<std::mutex> lock(managedMutex, std::try_to_lock);
        if (!lock) return 0;
        auto it = managed.find(run);
        return it == managed.end() ? -1 : it->second->channelState();
    }
    catch (...) { return -1; }
}

extern "C" EXPORT_FLAG int qmtStopTrader(const char* run) noexcept
{
    try
    {
        std::lock_guard<std::mutex> lock(managedMutex);
        auto it = managed.find(run);
        if (it == managed.end()) return 0;
        it->second->release();
        return 1;
    }
    catch (...) { return 0; }
}
}
