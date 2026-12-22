#include "../../Includes/HftStrategyDefs.h"
#include "../../Includes/ITraderApi.h"
#include "../../Includes/WTSContractInfo.hpp"
#include "../../Includes/WTSDataDef.hpp"
#include "../../Includes/WTSError.hpp"
#include "../../Includes/WTSTradeDef.hpp"
#include "../../Includes/WTSVariant.hpp"
#include "../../QmtAdapters/trader/TradeOwner.h"
#include "../../QmtAdapters/common/RetainedValue.h"
#include "../../WTSTools/WTSBaseDataMgr.h"
#include "../../WTSTools/WTSHotMgr.h"
#include "../../WtCore/ActionPolicyMgr.h"
#include "../../WtCore/HftStraContext.h"
#include "../../WtCore/TraderAdapter.h"
#include "../../WtCore/WtCtaEngine.h"
#include "../../WtCore/WtDtMgr.h"
#include "../../WtCore/WtHelper.h"
#include "../../WtCore/WtHftEngine.h"
#include "../../WtCore/WtSelEngine.h"
#include "../../WtCore/ParserAdapter.h"
#include "../../WtCore/SelStraContext.h"

#include <boost/filesystem.hpp>
#include <chrono>
#include <climits>
#include <condition_variable>
#include <cstring>
#include <deque>
#include <filesystem>
#include <fstream>
#include <future>
#include <iostream>
#include <memory>
#include <mutex>
#include <stdexcept>
#include <string>
#include <thread>
#include <vector>

USING_NS_WTP;

namespace
{
namespace fs = std::filesystem;
constexpr uint32_t TradingDay = 20251201;
constexpr const char* Code = "SSE.ETF.510300";

void check(bool condition, const char* message)
{
	if (!condition)
		throw std::runtime_error(message);
}

struct Release
{
	void operator()(WTSObject* object) const
	{
		if (object)
			object->release();
	}
};

struct Workspace
{
	const fs::path path = fs::temp_directory_path() / boost::filesystem::unique_path("wt-trader-reject-%%%%-%%%%").string();
	Workspace() { fs::create_directory(path); }
	~Workspace()
	{
		std::error_code error;
		fs::remove_all(path, error);
	}
};

void checkParserWorkers(char** modules)
{
	Workspace work;
	std::unique_ptr<WTSVariant, Release> config(WTSVariant::createObject());
	config->append("path", (work.path / "missing.shm").string().c_str());
	config->append("host", "127.0.0.1");
	config->append("tcp_host", "127.0.0.1");
	config->append("mcast_host", "239.0.0.1");
	config->append("local_host", "127.0.0.1");
	for (int index = 0; index < 4; ++index)
	{
		auto module = DLLHelper::load_library(modules[index]);
		check(module != nullptr, "parser module could not be loaded");
		auto create = reinterpret_cast<FuncCreateParser>(DLLHelper::get_symbol(module, "createParser"));
		auto destroy = reinterpret_cast<FuncDeleteParser>(DLLHelper::get_symbol(module, "deleteParser"));
		check(create && destroy, "missing parser factory");
		auto api = create();
		check(api != nullptr, "parser construction failed");
		// Without an SDK instance XTP still starts its own Asio worker.
		if (index != 3)
			check(api->init(config.get()), "parser init failed");
		check(api->connect(), "parser worker did not start");
		api->release();
		destroy(api);
		DLLHelper::free_library(module);
	}
}

template<class Engine>
void checkTickerPublication(WTSBaseDataMgr& base)
{
	struct Probe final : Engine
	{
		unsigned received = 0;
		void on_tick(const char*, WTSTickData*) override { ++received; }
		void on_session_begin() override {}
		void on_init() override
		{
			// The parser is already running when the engine initializes strategies.
			std::async(std::launch::async, [this] { send(); }).get();
			check(received == 0, "quote reached a strategy during ticker startup");
		}
		void send()
		{
			std::unique_ptr<WTSTickData, Release> tick(WTSTickData::create("510300"));
			tick->setContractInfo(this->get_basedata_mgr()->getContract("510300", "SSE"));
			auto& raw = tick->getTickStruct();
			raw.action_date = raw.trading_date = 20000103;
			raw.action_time = 93000000;
			this->handle_push_quote(tick.get());
		}
	};
	WTSHotMgr hot;
	WtDtMgr data;
	TraderAdapterMgr traders;
	Probe engine;
	std::unique_ptr<WTSVariant, Release> config(WTSVariant::createObject());
	auto product = WTSVariant::createObject();
	product->append("session", "SD0930");
	config->append("product", product, false);
	engine.init(config.get(), &base, &data, &hot, nullptr);
	engine.set_adapter_mgr(&traders);
	engine.run();
	engine.send();
	check(engine.received == 1, "ready ticker did not dispatch the quote");
	engine.stop();
	engine.stop();
	engine.send();
	check(engine.received == 1, "stopped ticker dispatched a quote");
}

void checkSelShutdown(WTSBaseDataMgr& base, bool stopFromCallback)
{
	using namespace std::chrono_literals;
	auto owner = std::make_unique<ParserAdapterMgr>();
	auto& parsers = *owner;
	TraderAdapterMgr traders;
	WtDtMgr data;
	WTSHotMgr hot;
	struct ProbeEngine final : WtSelEngine
	{
		unsigned received = 0;
		bool warming = true;
		std::thread::id caller;

		bool workerRunning() const { return bool(_thrd_task); }

		void on_tick(const char* code, WTSTickData* tick) override
		{
			if (warming)
			{
				WtSelEngine::on_tick(code, tick);
				return;
			}
			WtEngine::on_tick(code, tick);
			check(workerRunning(), "nonzero SEL tick did not start the portfolio worker");
			++received;
			check(std::strcmp(code, Code) == 0, "unexpected SEL contract");
			caller = std::this_thread::get_id();
			on_minute_end(TradingDay, 1011);
			on_minute_end(TradingDay, 1011);
		}
	};
	struct ScheduleProbe final : SelStraContext
	{
		ProbeEngine& engine;
		ParserAdapterMgr& parsers;
		std::promise<bool> entered;
		std::promise<void> resume;
		unsigned initialized = 0;
		unsigned scheduled = 0;
		void on_init() override { ++initialized; }
		bool reentrant = false;

		ScheduleProbe(ProbeEngine& owner, ParserAdapterMgr& manager)
			: SelStraContext(&owner, "sel-probe", 0), engine(owner), parsers(manager) {}

		bool on_schedule(uint32_t date, uint32_t minute, uint32_t fire) override
		{
			if (++scheduled != 1)
				return false;
			if (reentrant)
				engine.stop_request();
			entered.set_value(initialized == 1 && date == TradingDay && minute == 1011 && fire == 1012 &&
				engine.caller == std::this_thread::get_id() && (!reentrant || !parsers.stop()));
			check(resume.get_future().wait_for(5s) == std::future_status::ready, "SEL task never resumed");
			return true;
		}
	};
	struct ExternalParser final : IParserApi
	{
		unsigned& releases;
		explicit ExternalParser(unsigned& count) : releases(count) {}
		bool init(WTSVariant*) override { return true; }
		void release() override { ++releases; }
	};

	auto engine = std::make_unique<ProbeEngine>();
	auto task = std::make_shared<ScheduleProbe>(*engine, parsers);
	task->reentrant = stopFromCallback;
	std::unique_ptr<WTSVariant, Release> config(WTSVariant::createObject());
	auto product = WTSVariant::createObject();
	product->append("session", "SD0930");
	config->append("product", product, false);
	engine->init(config.get(), &base, &data, &hot, nullptr);
	engine->set_adapter_mgr(&traders);
	engine->addContext(task, 0, 1012, TPT_Daily, true, "CHINA", "SD0930");
	engine->run();

	unsigned releases = 0;
	auto adapter = std::make_shared<ParserAdapter>();
	check(adapter->initExt("sel", new ExternalParser(releases), engine.get(), &base), "SEL parser init failed");
	check(parsers.addAdapter("sel", adapter), "SEL parser registration failed");
	auto oldHandle = parsers.getAdapter("sel");
	auto send = [&] {
		std::unique_ptr<WTSTickData, Release> tick(WTSTickData::create("510300"));
		auto& raw = tick->getTickStruct();
		std::strcpy(raw.exchg, "SSE");
		// An older quote takes the price-only path regardless of the wall clock.
		raw.action_date = raw.trading_date = 20000103;
		raw.action_time = 93000000;
		raw.volume = 100;
		raw.price = 4.25;
		oldHandle->handleQuote(tick.get(), 0);
	};
	// Both cache entries must survive a short-lived parser thread and its object pool.
	auto contract = base.getContract("510300", "SSE");
	const char* hotCode = "SSE.ETF.HOT";
	contract->setHotFlag(1, hotCode);
	std::async(std::launch::async, send).get();
	contract->setHotFlag(0);
	for (const char* code : {Code, hotCode})
	{
		std::unique_ptr<WTSTickData, Release> last(data.grab_last_tick(code));
		check(last && last->price() == 4.25 && std::strcmp(last->code(), code) == 0,
			"SEL tick cache did not outlive the producer");
	}
	engine->warming = false;
	auto entered = task->entered.get_future();
	auto quote = std::async(std::launch::async, send);
	check(entered.wait_for(5s) == std::future_status::ready && entered.get(),
		"SEL tick did not enter or callback attempted synchronous teardown");
	if (stopFromCallback)
		check(!parsers.getAdapter("sel"), "a new adapter lookup succeeded during shutdown");

	std::future<void> second;
	if (!stopFromCallback)
	{
		// Tick arriving during a scheduled decision must not consume partial signals.
		second = std::async(std::launch::async, send);
		check(second.wait_for(50ms) == std::future_status::timeout, "SEL Tick ran during a scheduled decision");
	}
	auto shutdown = std::async(std::launch::async, [&] {
		engine->stop_request();
		return parsers.stop();
	});
	const auto deadline = std::chrono::steady_clock::now() + 5s;
	while (parsers.getAdapter("sel") && std::chrono::steady_clock::now() < deadline)
		std::this_thread::yield();
	check(!parsers.getAdapter("sel"), "host did not close the parser registry");
	const bool blocked = shutdown.wait_for(50ms) == std::future_status::timeout;
	task->resume.set_value();
	quote.get();
	if (second.valid())
		second.get();
	check(shutdown.get() && blocked && releases == 0, "parser shutdown returned with an active SEL quote");
	send();
	engine->on_minute_end(20251202, 1011);
	check(engine->received == 1 && task->scheduled == 1, "stale SEL quote or duplicate scheduled task");
	task.reset();
	engine->stop();
	check(!engine->workerRunning(), "SEL portfolio worker survived shutdown");
	engine.reset();
	send();
	if (stopFromCallback)
		parsers.release();
	owner.reset();
	check(releases == 1, "parser owner failed to release its plugin");
	adapter->release();
	check(releases == 1 && !adapter->run(), "repeated shutdown released or restarted the parser");
}

class RejectProbeStrategy final : public HftStrategy
{
public:
	RejectProbeStrategy() : HftStrategy("reject-probe") {}
	const char* getName() override { return "reject-probe"; }
	const char* getFactName() override { return "native-regression"; }
	void on_init(IHftStraCtx*) override {}

	void on_channel_ready(IHftStraCtx*) override
	{
		std::lock_guard<std::mutex> lock(_mtx);
		_ready = true;
		_cv.notify_all();
	}

	void on_entrust(uint32_t localid, bool bSuccess, const char* message, const char* userTag) override
	{
		std::lock_guard<std::mutex> lock(_mtx);
		check(!bSuccess, "expected failed entrust callback");
		check(message && *message, "expected non-empty rejection message");
		check(std::this_thread::get_id() != _callerThread, "on_entrust must be delivered asynchronously");
		check(userTag && *userTag, "on_entrust arrived before HftStraBaseCtx registered userTag");
		_events.push_back({ localid, std::string(userTag), std::string(message) });
		_cv.notify_all();
	}

	struct Event
	{
		uint32_t localid;
		std::string userTag;
		std::string message;
	};

	void waitReady()
	{
		std::unique_lock<std::mutex> lock(_mtx);
		check(_cv.wait_for(lock, std::chrono::seconds(5), [&] { return _ready; }), "channel did not become ready");
	}

	void waitCount(size_t count)
	{
		std::unique_lock<std::mutex> lock(_mtx);
		check(_cv.wait_for(lock, std::chrono::seconds(5), [&] { return _events.size() >= count; }),
			"timed out waiting for on_entrust");
	}

	size_t count()
	{
		std::lock_guard<std::mutex> lock(_mtx);
		return _events.size();
	}

	Event event(size_t index)
	{
		std::lock_guard<std::mutex> lock(_mtx);
		return _events.at(index);
	}

private:
	const std::thread::id _callerThread = std::this_thread::get_id();
	std::mutex _mtx;
	std::condition_variable _cv;
	bool _ready = false;
	std::vector<Event> _events;
};

class AsyncRejectTraderApi final : public ITraderApi
{
public:
	enum class Mode
	{
		PreDispatchFailure,
		ImmediateNotCalled,
		UnknownThenNotCalled,
		SynchronousFailure,
		BlockedInsert,
		SplitOverlap,
	};

	std::promise<void> inserting;
	std::promise<void> complete;
	std::promise<void> cancelling;
	std::promise<void> finishCancel;
	std::atomic<unsigned> releases{0};

	void setMode(Mode mode)
	{
		_mode = mode;
	}

	bool init(WTSVariant*) override { return true; }

	explicit AsyncRejectTraderApi(WTSContractInfo* contract) : _contract(contract) {}

	void release() override
	{
		++releases;
		_owner.stop();
		check(!_spi, "trade owner stopped with a live strategy sink");
	}

	void registerSpi(ITraderSpi* listener) override { _owner.call([&] { _spi = listener; }); }

	// 连接返回前完成登录和初始查询，拒单回报仍由交易线程异步派发。
	void connect() override
	{
		_owner.call([this] {
			if (_spi)
				_spi->handleEvent(WTE_Connect, 0);
		});
	}

	void disconnect() override {}
	bool isConnected() override { return true; }

	int login(const char*, const char*, const char*) override
	{
		_owner.call([this] {
			if (_spi)
				_spi->onLoginResult(true, "", TradingDay);
		});
		return 0;
	}

	int logout() override { return 0; }

	bool makeEntrustID(char* buffer, int length) override
	{
		// The first callback is already queued on this owner. Only let it run as
		// the splitter enters the second child's synchronous API call.
		if (_mode == Mode::SplitOverlap && ++_splitChildren == 2)
			_secondChildEntered.set_value();
		return _owner.call([&] {
			if (!buffer || length < 16)
				return false;
			const std::string id = "entrust-" + std::to_string(++_seq);
			std::strncpy(buffer, id.c_str(), static_cast<size_t>(length - 1));
			buffer[length - 1] = '\0';
			return true;
		});
	}

	int orderInsert(WTSEntrust* entrust) override
	{
		if (!entrust)
			return -1;
		const auto mode = _mode;
		if (mode == Mode::BlockedInsert)
		{
			inserting.set_value();
			check(complete.get_future().wait_for(std::chrono::seconds(5)) == std::future_status::ready,
				"orderInsert not resumed");
			return -1;
		}
		if (mode == Mode::SynchronousFailure)
			return -1;
		auto row = _owner.call([&] {
			auto copy = std::shared_ptr<WTSEntrust>(guanheng::qmt::copyEntrust(*entrust));
			if (mode == Mode::UnknownThenNotCalled)
			{
				_pendingUnknown.push_back(std::move(copy));
				return std::shared_ptr<WTSEntrust>{};
			}
			_lastRejected = copy;
			return copy;
		});
		if (!row)
			return 0;
		const std::string reason = (mode == Mode::PreDispatchFailure)
			? "QMT trading writes disabled"
			: "QMT placement not called";
		const bool firstChild = mode == Mode::SplitOverlap && _splitChildren == 1;
		_owner.post([this, row, reason, firstChild] {
			if (firstChild)
				check(_secondChildEntered.get_future().wait_for(std::chrono::seconds(5)) == std::future_status::ready,
					"split did not enter the second child API call");
			emitReject(row.get(), reason);
		});
		return 0;
	}

	void postDuplicateReject(const std::string& reason)
	{
		_owner.call([&] {
			check(bool(_lastRejected), "no previous rejected order to duplicate");
			emitReject(_lastRejected.get(), reason);
		});
	}

	void resolvePendingNotCalled()
	{
		_owner.post([this] {
			check(!_pendingUnknown.empty(), "no pending unknown order");
			_lastRejected = std::move(_pendingUnknown.front());
			_pendingUnknown.pop_front();
			emitReject(_lastRejected.get(), "QMT placement not called");
		});
	}

	void reportOrder(unsigned id, bool terminal = false)
	{
		_owner.call([&] {
			std::unique_ptr<WTSOrderInfo, Release> row(WTSOrderInfo::create());
			row->setContractInfo(_contract);
			row->setCode(_contract->getCode());
			row->setExchange(_contract->getExchg());
			row->setUserTag(("otp.reject-test." + std::to_string(id)).c_str());
			row->setOrderID(std::to_string(id).c_str());
			row->setDirection(WDT_LONG);
			row->setOffsetType(WOT_OPEN);
			row->setOrderFlag(WOF_NOR);
			row->setPrice(4.25);
			row->setVolume(100);
			row->setVolLeft(terminal ? 0 : 100);
			row->setVolTraded(terminal ? 100 : 0);
			row->setOrderState(terminal ? WOS_AllTraded : WOS_NotTraded_Queuing);
			_spi->onPushOrder(row.get());
		});
	}

	int orderAction(WTSEntrustAction* action) override
	{
		const auto id = std::stoul(action->getOrderID());
		if (id == 3)
		{
			cancelling.set_value();
			check(finishCancel.get_future().wait_for(std::chrono::seconds(5)) == std::future_status::ready,
				"orderAction not resumed");
		}
		// Synchronous reports can invalidate the current and next order.
		reportOrder(id, true);
		if (id == 1)
			reportOrder(2, true);
		return 0;
	}

	int queryAccount() override
	{
		_owner.call([this] {
			if (!_spi)
				return;
			std::unique_ptr<WTSArray, Release> rows(WTSArray::create());
			_spi->onRspAccount(rows.get());
		});
		return 0;
	}

	int queryPositions() override
	{
		_owner.call([this] {
			if (!_spi)
				return;
			std::unique_ptr<WTSArray, Release> rows(WTSArray::create());
			// 现货 ETF 不可裸卖。给相反方向挂单用例提供 100 股昨仓。
			auto* position = WTSPositionItem::create(_contract->getCode(), "CNY", _contract->getExchg());
			position->setContractInfo(_contract);
			position->setDirection(WDT_LONG);
			position->setPrePosition(100);
			position->setAvailPrePos(100);
			position->setNewPosition(0);
			position->setAvailNewPos(0);
			rows->append(position, false);
			_spi->onRspPosition(rows.get());
		});
		return 0;
	}

	int queryOrders() override
	{
		_owner.call([this] {
			if (!_spi)
				return;
			std::unique_ptr<WTSArray, Release> rows(WTSArray::create());
			_spi->onRspOrders(rows.get());
		});
		return 0;
	}

	int queryTrades() override
	{
		_owner.call([this] {
			if (!_spi)
				return;
			std::unique_ptr<WTSArray, Release> rows(WTSArray::create());
			_spi->onRspTrades(rows.get());
		});
		return 0;
	}

private:
	void emitReject(WTSEntrust* row, const std::string& reason)
	{
		if (!_spi)
			return;
		std::unique_ptr<WTSError, Release> err(WTSError::create(WEC_ORDERINSERT, reason.c_str()));
		_spi->onRspEntrust(row, err.get());
	}

	WTSContractInfo* _contract;
	ITraderSpi* _spi = nullptr;
	uint32_t _seq = 0;
	Mode _mode = Mode::PreDispatchFailure;
	size_t _splitChildren = 0;
	std::promise<void> _secondChildEntered;
	std::deque<std::shared_ptr<WTSEntrust>> _pendingUnknown;
	std::shared_ptr<WTSEntrust> _lastRejected;
	guanheng::qmt::TradeOwner _owner;
};
}

int main(int argc, char** argv)
{
	try
	{
		if (argc == 6 && std::strcmp(argv[1], "--parser-workers") == 0)
		{
			checkParserWorkers(argv + 2);
			return 0;
		}
		check(argc == 2, "expected fixture directory");
		const fs::path fixtures = argv[1];
		Workspace work;
		WtHelper::setGenerateDir((work.path / "generated").string().c_str());

		WTSBaseDataMgr base;
		check(base.loadSessions((fixtures / "sessions.json").string().c_str()), "could not load sessions");
		check(base.loadCommodities((fixtures / "commodities.json").string().c_str()), "could not load commodities");
		check(base.loadContracts((fixtures / "contracts.json").string().c_str()), "could not load contracts");
		auto contract = base.getContract("510300", "SSE");
		check(contract != nullptr, "missing ETF contract");
		contract->setVolumeLimits(0, 100);
		checkTickerPublication<WtCtaEngine>(base);
		checkTickerPublication<WtHftEngine>(base);
		checkSelShutdown(base, false);
		checkSelShutdown(base, true);

		const fs::path policyFile = work.path / "actpolicy.json";
		{
			std::ofstream out(policyFile);
			out << R"({"default":{"order":[{"action":"open"},{"action":"close"}]}})";
			check(out.good(), "could not write action policy");
		}
		ActionPolicyMgr policy;
		check(policy.init(policyFile.string().c_str()), "could not load action policy");

		WTSHotMgr hot;
		WtDtMgr data;
		WtHftEngine engine;
		std::unique_ptr<WTSVariant, Release> config(WTSVariant::createObject());
		engine.init(config.get(), &base, &data, &hot, nullptr);
		engine.set_date_time(TradingDay, 931);

		AsyncRejectTraderApi api(contract);
		TraderAdapterMgr traders;
		auto channel = std::make_shared<TraderAdapter>();
		check(traders.addAdapter("reject-test", channel), "channel registration failed");
		auto& adapter = *channel;
		channel.reset();
		RejectProbeStrategy strategy;
		auto context = std::make_shared<HftStraContext>(&engine, strategy.id(), false, 0);
		context->set_strategy(&strategy);
		context->setTrader(&adapter);
		check(adapter.initExt("reject-test", &api, &base, &policy), "TraderAdapter::initExt failed");
		adapter.addSink(context.get());
		check(adapter.run(), "TraderAdapter::run failed");
		strategy.waitReady();
		check(adapter.isReady(), "TraderAdapter should be ready");

		// Path 1 & 2: 无门控立即异步拒单（重复 25 轮压力验证），核实 HftStraBaseCtx 绝不会出现空 userTag，
		// localid 归属准确、未完成量回滚为 0，且重复拒单只回报一次。
		size_t expectedEvents = 0;
		for (int i = 0; i < 25; ++i)
		{
			api.setMode((i % 2 == 0)
				? AsyncRejectTraderApi::Mode::PreDispatchFailure
				: AsyncRejectTraderApi::Mode::ImmediateNotCalled);
			const std::string tag = i == 0 ? std::string(96, 't') : "tag-" + std::to_string(i);
			auto ids = context->stra_buy(Code, 4.25, 100, tag.c_str(), 0, false);
			check(ids.size() == 1 && ids[0] != UINT_MAX, "stra_buy() did not return a valid localid");
			strategy.waitCount(++expectedEvents);
			auto ev = strategy.event(expectedEvents - 1);
			check(ev.localid == ids[0], "on_entrust localid mismatch");
			check(ev.userTag == tag, "on_entrust userTag mismatch");
			check(context->stra_get_undone(Code) == 0, "undone qty did not roll back after immediate rejection");
		}
		api.postDuplicateReject("duplicate rejection");
		check(strategy.count() == expectedEvents && context->stra_get_undone(Code) == 0,
			"duplicate rejection must not fire on_entrust twice or underflow undone qty");

		// The first rejection blocks the owner until the second child is about to
		// call it. Both calls can finish only if the strategy holds no tag lock.
		api.setMode(AsyncRejectTraderApi::Mode::SplitOverlap);
		auto splitIds = context->stra_buy(Code, 4.25, 200, "split-overlap", 0, false);
		check(splitIds.size() == 2 && splitIds[0] != UINT_MAX && splitIds[1] != UINT_MAX
			&& splitIds[0] != splitIds[1], "buy did not split into two child orders");
		strategy.waitCount(expectedEvents + 2);
		for (size_t i = 0; i < splitIds.size(); ++i)
		{
			auto ev = strategy.event(expectedEvents + i);
			check(ev.localid == splitIds[i] && ev.userTag == "split-overlap", "split child lost its own ID or tag");
		}
		expectedEvents += 2;
		check(strategy.count() == expectedEvents && context->stra_get_undone(Code) == 0,
			"split rejection did not roll back each child's quantity exactly once");

		// Path 3: OUTCOME_UNKNOWN 保持未完成量不变，直到确认 NOT_CALLED 后以原 userTag 回报一次并回滚。
		api.setMode(AsyncRejectTraderApi::Mode::UnknownThenNotCalled);
		auto ids3 = context->stra_buy(Code, 4.25, 100, "tag-unknown", 0, false);
		check(ids3.size() == 1 && ids3[0] != UINT_MAX, "stra_buy() failed for path 3");
		std::this_thread::sleep_for(std::chrono::milliseconds(50));
		check(context->stra_get_undone(Code) == 100 && strategy.count() == expectedEvents,
			"OUTCOME_UNKNOWN must retain undone qty and not emit premature rejection");
		api.postDuplicateReject("duplicate while another child is pending");
		check(context->stra_get_undone(Code) == 100 && strategy.count() == expectedEvents,
			"repeat rejection changed another order's outstanding quantity");
		api.resolvePendingNotCalled();
		strategy.waitCount(++expectedEvents);
		auto ev3 = strategy.event(expectedEvents - 1);
		check(ev3.localid == ids3[0] && ev3.userTag == "tag-unknown", "path 3 localid/userTag mismatch");
		check(context->stra_get_undone(Code) == 0, "undone qty did not roll back after path 3 NOT_CALLED");

		api.setMode(AsyncRejectTraderApi::Mode::UnknownThenNotCalled);
		auto buyIds = context->stra_buy(Code, 4.25, 100, "net-buy", 0, false);
		auto sellIds = context->stra_sell(Code, 4.25, 100, "net-sell", 0, true);
		check(buyIds.size() == 1 && sellIds.size() == 1 && context->stra_get_undone(Code) == 0,
			"opposite pending orders did not net to zero");
		api.resolvePendingNotCalled();
		strategy.waitCount(++expectedEvents);
		auto buyReject = strategy.event(expectedEvents - 1);
		check(buyReject.localid == buyIds[0] && buyReject.userTag == "net-buy" && context->stra_get_undone(Code) == -100,
			"buy rejection did not leave the outstanding sell intact");
		api.postDuplicateReject("duplicate buy");
		check(strategy.count() == expectedEvents && context->stra_get_undone(Code) == -100,
			"duplicate buy rejection changed the outstanding sell");
		api.resolvePendingNotCalled();
		strategy.waitCount(++expectedEvents);
		auto sellReject = strategy.event(expectedEvents - 1);
		check(sellReject.localid == sellIds[0] && sellReject.userTag == "net-sell" && context->stra_get_undone(Code) == 0,
			"sell rejection did not bring outstanding quantity back to zero");

		api.setMode(AsyncRejectTraderApi::Mode::SynchronousFailure);
		auto failed = context->stra_buy(Code, 4.25, 100, "sync-reject", 0, false);
		check(failed.size() == 1 && failed[0] == UINT_MAX && context->stra_get_undone(Code) == 0,
			"synchronous refusal left outstanding quantity");
		check(strategy.count() == expectedEvents, "synchronous refusal emitted an unexpected callback");

		api.reportOrder(1);
		api.reportOrder(2);
		check(adapter.cancel(Code, true) == OrderIDs{1}, "batch cancel used a stale order after callback");
		api.reportOrder(3);
		api.reportOrder(4); // Remains open when the broker thread exits.
		std::unique_ptr<OrderMap, Release> rows(adapter.getOrders(""));
		check(rows && rows->size() == 2 && rows->get(3) && rows->get(4), "wrong active orders after batch cancel");

		// Simulate executors still inside the broker while the runner is stopping.
		using namespace std::chrono_literals;
		auto cancel = std::async(std::launch::async, [&] { return adapter.cancel(3); });
		check(api.cancelling.get_future().wait_for(5s) == std::future_status::ready,
			"executor did not enter orderAction");
		api.setMode(AsyncRejectTraderApi::Mode::BlockedInsert);
		auto insert = std::async(std::launch::async, [&] {
			return adapter.openLong(Code, 4.25, 100, 0, contract);
		});
		check(api.inserting.get_future().wait_for(5s) == std::future_status::ready,
			"executor did not enter orderInsert");
		auto stopping = std::async(std::launch::async, [&] { traders.stop(); });
		const auto deadline = std::chrono::steady_clock::now() + 2s;
		while (adapter.isReady() && std::chrono::steady_clock::now() < deadline)
			std::this_thread::yield();
		check(!adapter.isReady() && !adapter.run() && !adapter.getOrders("") &&
			!adapter.cancel(3) && adapter.cancel(Code, true).empty() &&
			adapter.openLong(Code, 4.25, 100, 0, contract) == UINT_MAX,
			"stopping channel accepted another API call");
		check(stopping.wait_for(50ms) == std::future_status::timeout && api.releases == 0,
			"broker released during orderInsert");
		api.complete.set_value();
		check(insert.get() == UINT_MAX, "synchronous failure lost during shutdown");
		check(stopping.wait_for(50ms) == std::future_status::timeout && api.releases == 0,
			"broker released during orderAction");
		api.finishCancel.set_value();
		check(cancel.get(), "cancel lost during shutdown");
		stopping.get();
		check(rows->get(4)->retainCount() == 1, "adapter retained an active order after shutdown");
		check(static_cast<WTSOrderInfo*>(rows->get(3))->getPrice() == 4.25,
			"order snapshot did not survive broker shutdown");
		rows.reset();
		traders.stop();
		check(api.releases == 1 && adapter.getUndoneQty(Code) == 0,
			"trader release repeated or pending volume leaked");
		check(traders.getAdapter("reject-test").get() == &adapter,
			"adapter destroyed while still referenced by the HFT context");
		std::cout << "PASS: HFT split and async rejections through TradeOwner kept tags and rolled back each child once\n";
		return 0;
	}
	catch (const std::exception& error)
	{
		std::cerr << error.what() << '\n';
		return 1;
	}
}
