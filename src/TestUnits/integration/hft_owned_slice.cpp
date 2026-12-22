#include "../../Includes/CtaStrategyDefs.h"
#include "../../Includes/HftStrategyDefs.h"
#include "../../Includes/WTSDataDef.hpp"
#include "../../Includes/WTSVariant.hpp"
#include "../../WTSTools/WTSBaseDataMgr.h"
#include "../../WTSTools/WTSHotMgr.h"
#include "../../WtCore/CtaStraContext.h"
#include "../../WtCore/HftStraContext.h"
#include "../../WtCore/SelStraContext.h"
#include "../../WtCore/WtCtaEngine.h"
#include "../../WtCore/WtDtMgr.h"
#include "../../WtCore/WtHelper.h"
#include "../../WtCore/WtHftEngine.h"
#include "../../WtCore/WtSelEngine.h"
#include "../../WtDataStorage/DataDefine.h"

#include <boost/filesystem.hpp>
#include <cstring>
#include <filesystem>
#include <fstream>
#include <future>
#include <initializer_list>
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

struct FixtureBase : WTSBaseDataMgr
{
	uint32_t calcTradingDate(const char* pid, uint32_t date, uint32_t time, bool isSession) override
	{
		return date ? WTSBaseDataMgr::calcTradingDate(pid, date, time, isSession) : TradingDay;
	}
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
fs::path writeDmb(const fs::path& market, const char* subdir, BlockType type,
	std::initializer_list<Item> items, uint32_t date = TradingDay)
{
	const auto path = market / "rt" / subdir / "SSE" / "510300.dmb";
	fs::create_directories(path.parent_path());
	RTDayBlockHeader header{};
	std::memcpy(header._blk_flag, BLK_FLAG, FLAG_SIZE);
	header._type = type;
	header._version = BLOCK_VERSION_RAW_V2;
	header._size = header._capacity = static_cast<uint32_t>(items.size());
	header._date = date;
	std::ofstream output(path, std::ios::binary);
	output.write(reinterpret_cast<const char*>(&header), sizeof(header));
	output.write(reinterpret_cast<const char*>(items.begin()), items.size() * sizeof(Item));
	output.close();
	check(output.good(), "could not write realtime fixture");
	return path;
}

WTSBarStruct bar(uint32_t date, uint32_t time, double price)
{
	WTSBarStruct row{};
	row.date = date;
	row.time = time ? uint64_t(date - 19900000) * 10000 + time : 0;
	row.open = row.high = row.low = row.close = price;
	return row;
}

void writeHistory(const fs::path& market)
{
	auto write = [&](const char* folder, BlockType type, std::initializer_list<WTSBarStruct> bars) {
		auto path = market / "his" / folder / "SSE" / "510300.dsb";
		fs::create_directories(path.parent_path());
		BlockHeader header{};
		std::memcpy(header._blk_flag, BLK_FLAG, FLAG_SIZE);
		header._type = type;
		header._version = BLOCK_VERSION_RAW_V2;
		std::ofstream file(path, std::ios::binary);
		file.write(reinterpret_cast<const char*>(&header), sizeof(header));
		file.write(reinterpret_cast<const char*>(bars.begin()), bars.size() * sizeof(WTSBarStruct));
		check(file.good(), "could not write historical fixture");
	};
	write("day", BT_HIS_Day, {bar(20251127, 0, 10), bar(20251128, 0, 20)});
	write("min5", BT_HIS_Minute5, {bar(TradingDay, 935, 30), bar(TradingDay, 940, 40)});
}

void checkCutoff(IDataReader* reader)
{
	auto verify = [&](WTSKlinePeriod period, uint64_t cutoff, double expected) {
		std::unique_ptr<WTSKlineSlice, Release> result(reader->readKlineSlice(Code, period, 1, cutoff));
		check(result && result->size() == 1 && result->at(0)->close == expected, "incorrect historical cutoff");
	};
	verify(KP_DAY, 202511281459ULL, 10);
	verify(KP_DAY, 202511281500ULL, 20);
	verify(KP_Minute5, uint64_t(TradingDay) * 10000 + 935, 30);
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
			expected ? "realtime fixture was not mapped" : "realtime fixture is still mapped");
}
#endif

// WT keeps the Reader alive until process exit. Each fixture releases it before replacing mapped files.
void checkMinuteMapping(WtDtMgr& data, const fs::path& market)
{
	const auto bars = {bar(TradingDay, 931, 100), bar(TradingDay, 932, 101)};
	const auto path = writeDmb(market, "min1", BT_RT_Minute1, {bar(20251128, 1500, 99)}, 20251128);
	auto read = [&] {
		return std::unique_ptr<WTSKlineSlice, Release>(data.reader()->readKlineSlice(Code, KP_Minute1, 1));
	};
	{
		auto result = read();
		check(!result || result->empty(), "legacy reader exposed yesterday's minute rows");
	}
#ifdef __linux__
	checkMappings({path}, false);
#endif
	check(fs::remove(path), "stale minute mapping blocked replacement");
#ifdef __linux__
	writeDmb(market, "min1", BT_RT_Minute1, {bar(TradingDay, 931, 100)}, 20251128);
	{
		auto result = read();
		check(result && result->size() == 1 && result->at(0)->close == 100, "old header lost today's first bar");
	}
	const auto replacement = writeDmb(market / "replacement", "min1", BT_RT_Minute1, bars, 20251128);
	fs::rename(replacement, path);
#else
	writeDmb(market, "min1", BT_RT_Minute1, bars, 20251128);
#endif
	{
		auto result = read();
		check(result && result->size() == 1 && result->at(0)->close == 101,
			"legacy minute reader rejected today's rows under yesterday's header");
	}
}

class WindowStrategy : public CtaStrategy
{
public:
	explicit WindowStrategy(WtDtMgr& data) : CtaStrategy("cta-window"), _data(data) {}
	const char* getName() override { return "cta-window"; }
	const char* getFactName() override { return "native-regression"; }

	void on_init(ICtaStraCtx* context) override
	{
		auto expand = [&](const char* period, WTSKlinePeriod base, double first, double last) {
			using Slice = std::unique_ptr<WTSKlineSlice, Release>;
			Slice initialSlice(context->stra_get_bars(Code, period, 1));
			check(initialSlice && initialSlice->size() == 1 && initialSlice->at(0)->close == last, "incorrect initial CTA window");
			// Detect a borrowed pointer before expansion frees it, independent of allocator reuse.
			Slice cache(_data.get_kline_slice(Code, base, 1, 1));
			check(cache && cache->at(0) != initialSlice->at(0), "CTA exposed mutable bar cache");
			cache.reset();
			Slice large(context->stra_get_bars(Code, period, 100));
			check(large && large->size() == 2 && large->at(0)->close == first && large->at(1)->close == last,
				"incorrect expanded CTA window");
			check(initialSlice->size() == 1 && initialSlice->at(0)->close == last, "expansion invalidated the first CTA window");
		};
		expand("m1", KP_Minute1, 100, 101);
		expand("d1", KP_DAY, 10, 20);
		_ticks.reset(context->stra_get_ticks(Code, 1));
		std::unique_ptr<WTSTickSlice, Release> mapped(_data.get_tick_slice(Code, 1));
		check(_ticks && mapped && _ticks->at(0) != mapped->at(0), "CTA exposed mapped ticks");
	}

	void verifyTicks() const
	{
		check(_ticks && _ticks->size() == 1 && _ticks->at(0)->price == 102, "CTA lost ticks after unmapping");
	}

private:
	WtDtMgr& _data;
	std::unique_ptr<WTSTickSlice, Release> _ticks;
};

void checkCta(WTSVariant* config, FixtureBase& base, WTSHotMgr& hot, const fs::path& market, bool forceCache)
{
	WtDtMgr data;
	WtCtaEngine engine;
	engine.init(config, &base, &data, &hot, nullptr);
	check(data.init(config, &engine, forceCache), "could not load CTA reader");
	std::unique_ptr<IDataReader> reader(data.reader());
	engine.set_trading_date(TradingDay);
	engine.set_date_time(TradingDay, 932, 0, 932);
	checkMinuteMapping(data, market);
	WindowStrategy strategy(data);
	CtaStraContext context(&engine, strategy.id(), 0);
	context.set_strategy(&strategy);
	context.on_init();
	reader.reset();
	strategy.verifyTicks();
}

void checkSelSnapshot(WTSVariant* config, FixtureBase& base, WTSHotMgr& hot, const fs::path& market,
	uint64_t cutoff, bool forceCache)
{
	struct Probe : WtSelEngine
	{
		std::vector<uint32_t> events;
		std::vector<WTSBarStruct> merged;
		void on_bar(const char*, const char*, uint32_t times, WTSBarStruct* row) override
		{
			if (times == 3)
				merged.push_back(*row);
			else
				events.push_back(row->time % 10000);
		}
	};
	WtDtMgr data;
	Probe engine;
	engine.init(config, &base, &data, &hot, nullptr);
	check(data.init(config, &engine, forceCache), "could not load SEL reader");
	std::unique_ptr<IDataReader> reader(data.reader());
	engine.set_trading_date(TradingDay);
	engine.set_date_time(TradingDay, 932);
	auto minute = [](uint32_t time, double price) {
		auto row = bar(TradingDay, time, price);
		row.vol = 100;
		return row;
	};
	const auto path = writeDmb(market, "min1", BT_RT_Minute1,
		{minute(931, 100), minute(932, 101), minute(933, 102)});
	auto publish = [&](uint32_t size) {
		std::fstream file(path, std::ios::binary | std::ios::in | std::ios::out);
		RTDayBlockHeader header{};
		file.read(reinterpret_cast<char*>(&header), sizeof(header));
		header._size = size;
		header._capacity = std::max(size, header._capacity);
		file.seekp(0);
		file.write(reinterpret_cast<const char*>(&header), sizeof(header));
		file.close();
		check(file.good(), "could not update minute fixture");
	};
	if (forceCache)
		publish(1);
	using Bars = std::unique_ptr<WTSKlineSlice, Release>;
	Bars snapshot(engine.get_kline_slice(1, Code, "m", 10, 1, cutoff));
	if (cutoff / 10000 == TradingDay)
		check(snapshot && snapshot->size() == 1 && snapshot->at(0)->close == 100, "incorrect SEL snapshot");
	else
		check(!snapshot || snapshot->empty(), "previous day exposed today's DMB");
	Bars stale(engine.get_kline_slice(1, Code, "m", 1, 3, cutoff));
	check(!stale || stale->empty(), "unclosed SEL snapshot became visible");
	if (forceCache)
	{
		// A current snapshot should refresh a partial bucket seeded before 09:32 arrived.
		publish(3);
		Bars current(engine.get_kline_slice(1, Code, "m", 1, 3, 202512010932ULL));
		check(!current || current->empty(), "partial SEL aggregate became visible");
	}
	engine.set_trading_date(TradingDay);
	engine.set_date_time(TradingDay, 933);
	engine.update_minute_bars(TradingDay, 933, 0);
	check(engine.events == std::vector<uint32_t>{933}, "SEL snapshot replayed old bars or lost subscription");
	check(engine.merged.size() == 1 && engine.merged.front().open == 100 &&
		engine.merged.front().close == 102 && engine.merged.front().vol == 300,
		"stale snapshot contaminated the first live aggregate");

	SelStraContext ctx(&engine, "sel-slice", 0);
	Bars day(ctx.stra_get_bars(Code, "d1", 1));
	check(day && day->at(0)->close == 20, "SEL on_init used a zero-date cutoff");
	Bars bars(ctx.stra_get_bars(Code, "m1", 1));
	Bars source(data.get_kline_slice(Code, KP_Minute1, 1, 1));
	check(bars && source && bars->at(0) != source->at(0), "SEL exposed borrowed bars during initialization");
	check(!data.get_tick_slice("", 1), "empty tick code was accepted");
	std::unique_ptr<WTSTickSlice, Release> ticks(ctx.stra_get_ticks(Code, 1));
	std::unique_ptr<WTSTickSlice, Release> mapped(data.get_tick_slice(Code, 1));
	check(ticks && mapped && ticks->at(0) != mapped->at(0), "SEL exposed borrowed ticks");
	mapped.reset();
	source.reset();

	reader.reset();
	check(ticks->at(0)->price == 102 && bars->at(0)->close == 102, "SEL lost retained slices");
}


void checkTickMapping(WtDtMgr& data, WtHftEngine& engine, const fs::path& path)
{
	auto read = [&] {
		return std::unique_ptr<WTSTickSlice, Release>(data.reader()->readTickSlice(Code, 2));
	};
	RTDayBlockHeader header{};
	auto publish = [&] {
		std::fstream file(path, std::ios::binary | std::ios::in | std::ios::out);
		file.write(reinterpret_cast<const char*>(&header), sizeof(header));
		file.close();
		check(file.good(), "could not update tick header");
	};
	header._size = header._capacity = 1;
	publish();
	engine.set_trading_date(TradingDay);
	engine.set_date_time(TradingDay, 932, 0, 932);
	check(read() != nullptr, "native reader rejected legacy tick metadata");

	std::memcpy(header._blk_flag, BLK_FLAG, FLAG_SIZE);
	header._version = BLOCK_VERSION_RAW_V2;
	header._type = BT_RT_Ticks;
	header._date = TradingDay;
	publish();
	check(read() != nullptr, "could not reopen corrected tick file");

	// As in WtDataWriter, append the storage before publishing the new capacity.
	const auto tick = tickAt<WTSTickStruct>(102);
	std::ofstream file(path, std::ios::binary | std::ios::app);
	file.write(reinterpret_cast<const char*>(&tick), sizeof(tick));
	file.close();
	check(file.good(), "could not grow tick file");
	header._size = header._capacity = 2;
	publish();
	{
		auto ticks = read();
		check(ticks && ticks->size() == 2, "reader did not remap expanded tick file");
	}
	header._capacity = 3;
	publish();
	check(!read(), "reader accepted capacity beyond the mapped file");
	header._capacity = 2;
	header._size = 3;
	publish();
	check(!read(), "reader accepted tick count beyond capacity");
#ifdef __linux__
	checkMappings({path}, false);
#endif
	header._size = 2;
	publish();
}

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
		check(argc == 3,
			"expected reader module directory and fixture directory");
		const fs::path fixtures = argv[2];
		Workspace work;
		const auto market = work.path / "market";
		WtHelper::setInstDir((fs::path(argv[1]).generic_string() + "/").c_str());
		WtHelper::setGenerateDir((work.path / "generated").string().c_str());

		FixtureBase base;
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
		writeHistory(market);
		const auto ticks = writeDmb(market, "ticks", BT_RT_Ticks, {tickAt<WTSTickStruct>(102)});
		checkCta(config.get(), base, hot, market, false);
		checkCta(config.get(), base, hot, market, true);
		checkSelSnapshot(config.get(), base, hot, market, 202511281500ULL, false);
		checkSelSnapshot(config.get(), base, hot, market, uint64_t(TradingDay) * 10000 + 931, true);

		engine.init(config.get(), &base, &data, &hot, nullptr);
		check(data.init(config.get(), &engine), "could not load realtime reader");
		std::unique_ptr<IDataReader> reader(data.reader());
		const std::vector<fs::path> files = {
			writeDmb(market, "min1", BT_RT_Minute1, {bar(TradingDay, 931, 101)}),
			ticks,
			writeDmb(market, "orders", BT_RT_OrdDetail, {tickAt<WTSOrdDtlStruct>(103)}),
			writeDmb(market, "queue", BT_RT_OrdQueue, {tickAt<WTSOrdQueStruct>(104)}),
			writeDmb(market, "trans", BT_RT_Trnsctn, {tickAt<WTSTransStruct>(105)}),
		};

		checkTickMapping(data, engine, ticks);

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
		engine.on_session_end();
		checkCutoff(data.reader());
		reader.reset();
#ifdef __linux__
		checkMappings(files, false);
#endif
		for (const auto& file : files)
			check(fs::remove(file), "could not remove realtime fixture after close");
		strategy.verifySlices();
		std::cout << "PASS: C++ CTA retained slices across expansion and HFT retained slices after unmapping\n";
		return 0;
	}
	catch (const std::exception& error)
	{
		std::cerr << error.what() << '\n';
		return 1;
	}
}
