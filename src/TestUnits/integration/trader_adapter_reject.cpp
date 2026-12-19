#include "../../Includes/HftStrategyDefs.h"
#include "../../Includes/ITraderApi.h"
#include "../../Includes/WTSContractInfo.hpp"
#include "../../Includes/WTSDataDef.hpp"
#include "../../Includes/WTSError.hpp"
#include "../../Includes/WTSTradeDef.hpp"
#include "../../Includes/WTSVariant.hpp"
#include "../../QmtAdapters/trader/TradeOwner.h"
#include "../../WTSTools/WTSBaseDataMgr.h"
#include "../../WTSTools/WTSHotMgr.h"
#include "../../WtCore/ActionPolicyMgr.h"
#include "../../WtCore/HftStraContext.h"
#include "../../WtCore/TraderAdapter.h"
#include "../../WtCore/WtDtMgr.h"
#include "../../WtCore/WtHelper.h"
#include "../../WtCore/WtHftEngine.h"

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
		SplitOverlap,
	};

	void setMode(Mode mode)
	{
		_mode = mode;
	}

	bool init(WTSVariant*) override { return true; }

	void release() override
	{
		_owner.stop();
	}

	void registerSpi(ITraderSpi* listener) override { _owner.call([&] { _spi = listener; }); }

	void connect() override {}

	void startSession()
	{
		_owner.post([this] {
			if (_spi)
				_spi->handleEvent(WTE_Connect, 0);
		});
	}

	void disconnect() override {}
	bool isConnected() override { return true; }

	int login(const char*, const char*, const char*) override
	{
		_owner.post([this] {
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
		if (mode == Mode::SynchronousFailure)
			return -1;
		auto row = _owner.call([&] {
			auto copy = std::shared_ptr<WTSEntrust>(cloneEntrust(entrust), Release{});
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

	int orderAction(WTSEntrustAction*) override { return 0; }

	int queryAccount() override
	{
		_owner.post([this] {
			if (!_spi)
				return;
			std::unique_ptr<WTSArray, Release> rows(WTSArray::create());
			_spi->onRspAccount(rows.get());
		});
		return 0;
	}

	int queryPositions() override
	{
		_owner.post([this] {
			if (!_spi)
				return;
			std::unique_ptr<WTSArray, Release> rows(WTSArray::create());
			_spi->onRspPosition(rows.get());
		});
		return 0;
	}

	int queryOrders() override
	{
		_owner.post([this] {
			if (!_spi)
				return;
			std::unique_ptr<WTSArray, Release> rows(WTSArray::create());
			_spi->onRspOrders(rows.get());
		});
		return 0;
	}

	int queryTrades() override
	{
		_owner.post([this] {
			if (!_spi)
				return;
			std::unique_ptr<WTSArray, Release> rows(WTSArray::create());
			_spi->onRspTrades(rows.get());
		});
		return 0;
	}

private:
	static WTSEntrust* cloneEntrust(WTSEntrust* src)
	{
		WTSEntrust* row = WTSEntrust::create(src->getCode(), src->getVolume(), src->getPrice(), src->getExchg(), src->getBusinessType());
		row->setContractInfo(src->getContractInfo());
		row->setEntrustID(src->getEntrustID());
		row->setUserTag(src->getUserTag());
		row->setDirection(src->getDirection());
		row->setOffsetType(src->getOffsetType());
		row->setPriceType(src->getPriceType());
		row->setOrderFlag(src->getOrderFlag());
		return row;
	}

	void emitReject(WTSEntrust* row, const std::string& reason)
	{
		if (!_spi)
			return;
		std::unique_ptr<WTSError, Release> err(WTSError::create(WEC_ORDERINSERT, reason.c_str()));
		_spi->onRspEntrust(row, err.get());
	}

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

		AsyncRejectTraderApi api;
		TraderAdapter adapter;
		RejectProbeStrategy strategy;
		auto context = std::make_shared<HftStraContext>(&engine, strategy.id(), false, 0);
		context->set_strategy(&strategy);
		context->setTrader(&adapter);
		check(adapter.initExt("reject-test", &api, &base, &policy), "TraderAdapter::initExt failed");
		adapter.addSink(context.get());
		check(adapter.run(), "TraderAdapter::run failed");
		api.startSession();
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
		auto sellIds = context->stra_sell(Code, 4.25, 100, "net-sell", 0, false);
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

		adapter.release();
		std::cout << "PASS: HFT split and async rejections through TradeOwner kept tags and rolled back each child once\n";
		return 0;
	}
	catch (const std::exception& error)
	{
		std::cerr << error.what() << '\n';
		return 1;
	}
}
