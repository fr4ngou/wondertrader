#include "../../Includes/IDataWriter.h"
#include "../../Includes/WTSDataDef.hpp"
#include "../../Includes/WTSVariant.hpp"
#include "../../Share/TimeUtils.hpp"
#include "../../WTSTools/WTSBaseDataMgr.h"
#include "../../WtDataStorage/DataDefine.h"
#include <boost/filesystem.hpp>
#include <cstring>
#include <filesystem>
#include <fstream>
#include <future>
#include <stdexcept>
#include <thread>

extern "C" IDataWriter* createWriter();
extern "C" void deleteWriter(IDataWriter*&);

namespace
{
namespace fs = std::filesystem;
using namespace std::chrono_literals;

struct Sink : IDataWriterSink
{
	WTSBaseDataMgr base;
	std::promise<void> tickWritten;
	IBaseDataMgr* getBDMgr() override { return &base; }
	bool canSessionReceive(const char*) override { return true; }
	void broadcastTick(WTSTickData*) override { tickWritten.set_value(); }
	void broadcastOrdQue(WTSOrdQueData*) override {}
	void broadcastOrdDtl(WTSOrdDtlData*) override {}
	void broadcastTrans(WTSTransData*) override {}
	CodeSet* getSessionComms(const char* sid) override { return base.getSessionComms(sid); }
	uint32_t getTradingDate(const char*) override { return TimeUtils::getCurDate(); }
	void outputLog(WTSLogLevel, const char*) override {}
};

void check(bool ok, const char* message)
{
	if (!ok)
		throw std::runtime_error(message);
}

std::string readFile(const fs::path& file)
{
	std::ifstream input(file, std::ios::binary);
	return {std::istreambuf_iterator<char>(input), {}};
}
}

int main(int argc, char** argv)
{
	static_assert(sizeof(WTSTickStruct) == 512 && sizeof(WTSBarStruct) == 88 && sizeof(RTDayBlockHeader) == 24);
	check(argc == 3, "expected fixtures and mode");
	Sink sink;
	const fs::path fixtures(argv[1]);
	check(sink.base.loadSessions((fixtures / "sessions.json").string().c_str()) &&
		sink.base.loadCommodities((fixtures / "commodities.json").string().c_str()) &&
		sink.base.loadContracts((fixtures / "contracts.json").string().c_str()), "cannot load fixture");

	const auto day = TimeUtils::getCurDate();
	const auto work = fs::temp_directory_path() / boost::filesystem::unique_path("wt-writer-%%%%-%%%%").string();
	const bool ticks = std::string(argv[2]) == "ticks";
	const auto root = work / "history", stage = work / "staging", guard = work / "drained";
	const auto minute = root / "rt/min1/SSE/510300.dmb", tick = root / "rt/ticks/SSE/510300.dmb";
	const auto minute5 = root / "rt/min5/SSE/510300.dmb";
	const auto staged = stage / "his/ticks/SSE" / std::to_string(day) / "510300.dsb";
	auto* cfg = WTSVariant::createObject();
	cfg->append("async", true);
	cfg->append("groupsize", 1000);
	cfg->append("path", root.string().c_str());
	cfg->append("clearafter", guard.string().c_str());
	cfg->append("disablehis", !ticks);
	cfg->append("disabletick", !ticks);
	if (ticks)
		cfg->append("tickstaging", stage.string().c_str());
	auto* writer = createWriter();
	check(writer->init(cfg, &sink), "cannot initialize Writer");
	auto* contract = sink.base.getContract("510300", "SSE");
	check(contract != nullptr, "missing contract");
	auto* quote = WTSTickData::create("510300");
	quote->setContractInfo(contract);
	auto& row = quote->getTickStruct();
	std::strcpy(row.exchg, "SSE");
	row.trading_date = row.action_date = day;
	row.action_time = 93001000;
	row.price = 3.5;
	row.volume = row.total_volume = 100;
	row.turn_over = row.total_turnover = 350;
	auto written = sink.tickWritten.get_future();
	check(writer->writeTick(quote, 0), "cannot submit Tick");
	check(written.wait_for(3s) == std::future_status::ready, "Writer did not process Tick");
	quote->release();
	const auto before = readFile(minute), before5 = readFile(minute5), beforeTick = readFile(tick);
	check(!before.empty() && !before5.empty() && (ticks != beforeTick.empty()), "wrong realtime output");
#ifdef __linux__
	check(readFile("/proc/self/maps").find(minute.string()) != std::string::npos, "Writer did not map DMB");
#endif
	writer->transHisData("SD0930");
	writer->transHisData("CMD_CLEAR_CACHE");
	std::this_thread::sleep_for(1200ms);
	check(readFile(minute) == before && readFile(minute5) == before5 && readFile(tick) == beforeTick && !fs::exists(staged) &&
		!fs::exists(root / "marker.ini"), "transfer started before strategy shutdown");
	const bool shutdown = std::string(argv[2]) == "shutdown";
	if (!shutdown)
	{
		std::ofstream(guard).close();
		for (int i = 0; i < 60 && (fs::exists(minute) || fs::exists(minute5) || fs::exists(tick)); ++i)
			std::this_thread::sleep_for(100ms);
		check(!fs::exists(minute) && !fs::exists(minute5) && !fs::exists(tick), "DMB still exists");
#ifdef __linux__
		check(readFile("/proc/self/maps").find((root / "rt/").string()) == std::string::npos, "Writer retained DMB");
#endif
		check(readFile(root / "marker.ini").find(std::to_string(day)) != std::string::npos, "missing marker");
		check(fs::exists(staged) == ticks && !fs::exists(root / "his/ticks"), "wrong Tick destination");
		check(!fs::exists(root / "his/min1") && !fs::exists(root / "his/day"), "Writer published bars");
	}
	writer->release();
	deleteWriter(writer);
	cfg->release();
	check(!shutdown || (readFile(minute) == before && readFile(minute5) == before5), "shutdown cleared active DMB");
	fs::remove_all(work);
}
