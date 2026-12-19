#include "../../Includes/HftStrategyDefs.h"
#include "../../Includes/WTSDataDef.hpp"
#include "../../Includes/WTSVariant.hpp"
#include "../../WTSTools/WTSBaseDataMgr.h"
#include "../../WTSTools/WTSHotMgr.h"
#include "../../WtCore/HftStraContext.h"
#include "../../WtCore/WtDtMgr.h"
#include "../../WtCore/WtHelper.h"
#include "../../WtCore/WtHftEngine.h"
#include "../../WtDataStorage/DataDefine.h"

#include <boost/filesystem.hpp>
#include <cstring>
#include <filesystem>
#include <fstream>
#include <future>
#include <iostream>
#include <memory>
#include <stdexcept>
#include <string>
#include <vector>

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
	void operator()(WTSObject* object) const { object->release(); }
};

struct Workspace
{
	const fs::path path = fs::temp_directory_path() / boost::filesystem::unique_path("wt-owned-slice-%%%%-%%%%").string();
	Workspace() { fs::create_directory(path); }
	~Workspace()
	{
		std::error_code error;
		fs::remove_all(path, error);
	}
};

template<class Item>
fs::path writeDmb(const fs::path& market, const char* subdir, BlockType type, const Item& item)
{
	const auto path = market / "rt" / subdir / "SSE" / "510300.dmb";
	fs::create_directories(path.parent_path());
	RTDayBlockHeader header{};
	std::memcpy(header._blk_flag, BLK_FLAG, FLAG_SIZE);
	header._type = type;
	header._version = BLOCK_VERSION_RAW_V2;
	header._size = header._capacity = 1;
	header._date = TradingDay;
	std::ofstream output(path, std::ios::binary);
	output.write(reinterpret_cast<const char*>(&header), sizeof(header));
	output.write(reinterpret_cast<const char*>(&item), sizeof(item));
	output.close();
	check(output.good(), "could not write realtime fixture");
	return path;
}

template<class Item>
Item tickAt(double price)
{
	Item item{};
	item.trading_date = item.action_date = TradingDay;
	item.action_time = 93100000;
	item.price = price;
	return item;
}

#ifdef __linux__
void checkMappings(const std::vector<fs::path>& paths, bool expected)
{
	std::ifstream maps("/proc/self/maps");
	check(maps.good(), "could not inspect realtime mappings");
	const std::string contents((std::istreambuf_iterator<char>(maps)), {});
	for (const auto& path : paths)
		check((contents.find(path.string()) != std::string::npos) == expected,
			expected ? "realtime fixture was not mapped" : "realtime fixture is still mapped after close");
}
#endif

class HoldingStrategy : public HftStrategy
{
public:
	HoldingStrategy() : HftStrategy("owned-slice") {}
	const char* getName() override { return "owned-slice"; }
	const char* getFactName() override { return "native-regression"; }
	void on_init(IHftStraCtx*) override {}

	void on_trade(IHftStraCtx* context, uint32_t, const char* code, bool, double, double, const char*) override
	{
		_bars.reset(context->stra_get_bars(code, "m1", 1));
		_ticks.reset(context->stra_get_ticks(code, 1));
		_details.reset(context->stra_get_order_detail(code, 1));
		_queue.reset(context->stra_get_order_queue(code, 1));
		_transactions.reset(context->stra_get_transaction(code, 1));
		verifySlices();
	}

	void verifySlices() const
	{
		check(_bars && _bars->size() == 1 && _bars->at(0)->close == 101, "expected the realtime bar");
		check(_ticks && _ticks->size() == 1 && _ticks->at(0)->price == 102, "expected the realtime tick");
		check(_details && _details->size() == 1 && _details->at(0)->price == 103, "expected the order detail");
		check(_queue && _queue->size() == 1 && _queue->at(0)->price == 104, "expected the order queue");
		check(_transactions && _transactions->size() == 1 && _transactions->at(0)->price == 105,
			"expected the transaction");
	}

private:
	std::unique_ptr<WTSKlineSlice, Release> _bars;
	std::unique_ptr<WTSTickSlice, Release> _ticks;
	std::unique_ptr<WTSOrdDtlSlice, Release> _details;
	std::unique_ptr<WTSOrdQueSlice, Release> _queue;
	std::unique_ptr<WTSTransSlice, Release> _transactions;
};
}

int main(int argc, char** argv)
{
	try
	{
		check(argc == 3, "expected reader module directory and fixture directory");
		const fs::path fixtures = argv[2];
		Workspace work;
		const auto market = work.path / "market";
		WtHelper::setInstDir((fs::path(argv[1]).generic_string() + "/").c_str());
		WtHelper::setGenerateDir((work.path / "generated").string().c_str());

		WTSBaseDataMgr base;
		check(base.loadSessions((fixtures / "sessions.json").string().c_str()), "could not load sessions");
		check(base.loadCommodities((fixtures / "commodities.json").string().c_str()), "could not load commodities");
		check(base.loadContracts((fixtures / "contracts.json").string().c_str()), "could not load contracts");
		WTSHotMgr hot;
		WtDtMgr data;
		HoldingStrategy strategy;
		WtHftEngine engine;
		std::unique_ptr<WTSVariant, Release> config(WTSVariant::createObject());
		std::unique_ptr<WTSVariant, Release> store(WTSVariant::createObject());
		store->append("path", market.string().c_str());
		config->append("store", store.get());
		engine.init(config.get(), &base, &data, &hot, nullptr);
		check(data.init(config.get(), &engine), "could not load realtime reader");

		WTSBarStruct bar{};
		bar.date = TradingDay;
		bar.time = uint64_t(TradingDay - 19900000) * 10000 + 931;
		bar.open = bar.high = bar.low = bar.close = 101;
		const std::vector<fs::path> files = {
			writeDmb(market, "min1", BT_RT_Minute1, bar),
			writeDmb(market, "ticks", BT_RT_Ticks, tickAt<WTSTickStruct>(102)),
			writeDmb(market, "orders", BT_RT_OrdDetail, tickAt<WTSOrdDtlStruct>(103)),
			writeDmb(market, "queue", BT_RT_OrdQueue, tickAt<WTSOrdQueStruct>(104)),
			writeDmb(market, "trans", BT_RT_Trnsctn, tickAt<WTSTransStruct>(105)),
		};

		data.enable_trading_day_rollover(true);
		engine.set_trading_day_clock(TradingDay, TradingDay, 932, 0, 932);
		engine.prepare_trading_day(TradingDay);

		auto context = std::make_shared<HftStraContext>(&engine, strategy.id(), false, 0);
		context->set_strategy(&strategy);
		context->on_init();
		engine.addContext(context);
		engine.on_session_begin();

		// Simulate the trader sink delivering a fill on its callback thread.
		std::async(std::launch::async, [&] { context->on_trade(1, Code, true, 100, 102); }).get();
#ifdef __linux__
		checkMappings(files, true);
#endif
		engine.set_date_time(TradingDay, 1500);
		engine.finish_trading_day(TradingDay);
#ifdef __linux__
		checkMappings(files, false);
#endif
		for (const auto& file : files)
			check(fs::remove(file), "could not remove realtime fixture after close");
		strategy.verifySlices();
		std::cout << "PASS: C++ HFT fill callback retained K-line, tick and L2 slices after close and unmapping\n";
		return 0;
	}
	catch (const std::exception& error)
	{
		std::cerr << error.what() << '\n';
		return 1;
	}
}
