#include "WtDataReader.h"

#include "../Includes/WTSVariant.hpp"
#include "../Share/TimeUtils.hpp"
#include "../Share/BarHistory.hpp"
#include "../Share/CodeHelper.hpp"
#include "../Share/StdUtils.hpp"

#include "../Includes/WTSContractInfo.hpp"
#include "../Includes/IBaseDataMgr.h"
#include "../Includes/IHotMgr.h"
#include "../Includes/WTSDataDef.hpp"

#include "../WTSUtils/WTSCmpHelper.hpp"
#include "../WTSUtils/WTSCfgLoader.h"

#include <filesystem>
#include <rapidjson/document.h>
namespace rj = rapidjson;

//By Wesley @ 2022.01.05
#include "../Share/fmtlib.h"
template<typename... Args>
inline void pipe_reader_log(IDataReaderSink* sink, WTSLogLevel ll, const char* format, const Args&... args)
{
	if (sink == NULL)
		return;

	const char* buffer = fmtutil::format(format, args...);

	sink->reader_log(ll, buffer);
}

extern "C"
{
	EXPORT_FLAG IDataReader* createDataReader()
	{
		IDataReader* ret = new WtDataReader();
		return ret;
	}

	EXPORT_FLAG void deleteDataReader(IDataReader* reader)
	{
		if (reader != NULL)
			delete reader;
	}
};

/*
 *	处理块数据
 */
bool proc_block_data(std::string& content, bool isBar, bool bKeepHead /* = true */)
{
	if (content.size() < BLOCK_HEADER_SIZE)
		return false;
	BlockHeader* header = (BlockHeader*)content.data();

	bool bCmped = header->is_compressed();
	bool bOldVer = header->is_old_version();

	//如果既没有压缩，也不是老版本结构体，则直接返回
	if (!bCmped && !bOldVer)
	{
		if (!bKeepHead)
			content.erase(0, BLOCK_HEADER_SIZE);
		return true;
	}

	std::string buffer;
	if (bCmped)
	{
		BlockHeaderV2* blkV2 = (BlockHeaderV2*)content.c_str();

		if (content.size() < sizeof(BlockHeaderV2) || content.size() - sizeof(BlockHeaderV2) != blkV2->_size)
		{
			return false;
		}

		//将文件头后面的数据进行解压
		buffer = WTSCmpHelper::uncompress_data(content.data() + BLOCK_HEADERV2_SIZE, (std::size_t)blkV2->_size);
	}
	else
	{
		if (!bOldVer)
		{
			//如果不是老版本，直接返回
			if (!bKeepHead)
				content.erase(0, BLOCK_HEADER_SIZE);
			return true;
		}
		else
		{
			buffer.append(content.data() + BLOCK_HEADER_SIZE, content.size() - BLOCK_HEADER_SIZE);
		}
	}

	if (bOldVer)
	{
		if (isBar)
		{
			std::string bufV2;
			if (buffer.size() % sizeof(WTSBarStructOld))
				return false;
			uint32_t barcnt = buffer.size() / sizeof(WTSBarStructOld);
			bufV2.resize(barcnt * sizeof(WTSBarStruct));
			WTSBarStruct* newBar = (WTSBarStruct*)bufV2.data();
			WTSBarStructOld* oldBar = (WTSBarStructOld*)buffer.data();
			for (uint32_t idx = 0; idx < barcnt; idx++)
			{
				newBar[idx] = oldBar[idx];
			}
			buffer.swap(bufV2);
		}
		else
		{
			uint32_t tick_cnt = buffer.size() / sizeof(WTSTickStructOld);
			std::string bufv2;
			bufv2.resize(sizeof(WTSTickStruct)*tick_cnt);
			WTSTickStruct* newTick = (WTSTickStruct*)bufv2.data();
			WTSTickStructOld* oldTick = (WTSTickStructOld*)buffer.data();
			for (uint32_t i = 0; i < tick_cnt; i++)
			{
				newTick[i] = oldTick[i];
			}
			buffer.swap(bufv2);
		}
	}

	if (bKeepHead)
	{
		content.resize(BLOCK_HEADER_SIZE);
		content.append(buffer);
		header = (BlockHeader*)content.data();
		header->_version = BLOCK_VERSION_RAW_V2;
	}
	else
	{
		content.swap(buffer);
	}

	return true;
}


WtDataReader::WtDataReader()
	: _last_time(0)
	, _base_data_mgr(NULL)
	, _hot_mgr(NULL)
{
}


WtDataReader::~WtDataReader()
{
}

void WtDataReader::init(WTSVariant* cfg, IDataReaderSink* sink, IHisDataLoader* loader /* = NULL */)
{
	IDataReader::init(cfg, sink, loader);

	_base_data_mgr = sink->get_basedata_mgr();
	_hot_mgr = sink->get_hot_mgr();

	if (cfg == NULL)
		return ;

	std::string root_dir = cfg->getCString("path");
	root_dir = StrUtil::standardisePath(root_dir);

	_rt_dir = root_dir + "rt/";

	_his_dir = cfg->getCString("his_path");
	if(!_his_dir.empty())
		_his_dir = StrUtil::standardisePath(_his_dir);
	else
		_his_dir = root_dir + "his/";

	_adjust_flag = cfg->getUInt32("adjust_flag");

	pipe_reader_log(sink, LL_INFO, "WtDataReader initialized, rt dir is {}, hist dir is {}, adjust_flag is {}", _rt_dir, _his_dir, _adjust_flag);

	/*
	 *	By Wesley @ 2021.12.20
	 *	先从extloader加载除权因子
	 *	如果加载失败，并且配置了除权因子文件，再加载除权因子文件
	 */
	bool bLoaded = loadStkAdjFactorsFromLoader();

	if (!bLoaded && cfg->has("adjfactor"))
		loadStkAdjFactorsFromFile(cfg->getCString("adjfactor"));
	else
		pipe_reader_log(sink, LL_INFO, "No adjusting factor file configured, loading skipped");
}

bool WtDataReader::loadStkAdjFactorsFromLoader()
{
	if (!_loader)
		return false;

	AdjFactorMap factors;
	const bool ret = _loader->loadAllAdjFactors(&factors, BarHistory::collectFactors<AdjFactorMap>);
	if (ret)
	{
		_adj_factors.swap(factors);
		pipe_reader_log(_sink, LL_INFO, "Adjusting factors of {} contracts loaded via extended loader", _adj_factors.size());
	}
	return ret;
}

bool WtDataReader::loadStkAdjFactorsFromFile(const char* adjfile)
{
	if(!StdFile::exists(adjfile))
	{
		pipe_reader_log(_sink,LL_ERROR, "Adjusting factors file {} not exists", adjfile);
		return false;
	}

	WTSVariant* doc = WTSCfgLoader::load_from_file(adjfile);
	if(doc == NULL)
	{
		pipe_reader_log(_sink, LL_ERROR, "Loading adjusting factors file {} failed", adjfile);
		return false;
	}

	uint32_t stk_cnt = 0;
	uint32_t fct_cnt = 0;
	for (const std::string& exchg : doc->memberNames())
	{
		WTSVariant* itemExchg = doc->get(exchg);
		for(const std::string& code : itemExchg->memberNames())
		{
			WTSVariant* ayFacts = itemExchg->get(code);
			if(!ayFacts || !ayFacts->isArray() || !ayFacts->size())
				continue;

			/*
			 *	By Wesley @ 2021.12.21
			 *	先检查code的格式是不是包含PID，如STK.600000
			 *	如果包含PID，则直接格式化，如果不包含，则强制为STK
			 */
			bool bHasPID = (code.find('.') != std::string::npos);

			std::string key;
			if (bHasPID)
				key = fmt::format("{}.{}", exchg, code);
			else
				key = fmt::format("{}.STK.{}", exchg, code);

			stk_cnt++;

			AdjFactorList& fctrLst = _adj_factors[key];
			if (fctrLst.empty())
				fctrLst.push_back({BarHistory::FirstDate, 1.});
			for (uint32_t i = 0; i < ayFacts->size(); i++)
			{
				WTSVariant* fItem = ayFacts->get(i);
				AdjFactor adjFact;
				adjFact._date = fItem->getUInt32("date");
				adjFact._factor = fItem->getDouble("factor");

				fctrLst.emplace_back(adjFact);
				fct_cnt++;
			}

			std::stable_sort(fctrLst.begin(), fctrLst.end(), [](const AdjFactor& left, const AdjFactor& right) {
				return left._date < right._date;
			});
		}
	}

	pipe_reader_log(_sink,LL_INFO, "{} adjusting factors of {} tickers loaded", fct_cnt, stk_cnt);
	doc->release();
	return true;
}

WTSTickSlice* WtDataReader::readTickSlice(const char* stdCode, uint32_t count, uint64_t etime /* = 0 */)
{
	CodeHelper::CodeInfo cInfo = CodeHelper::extractStdCode(stdCode, _hot_mgr);
	WTSCommodityInfo* commInfo = _base_data_mgr->getCommodity(cInfo._exchg, cInfo._product);
	const char* stdPID = commInfo->getFullPid();

	uint32_t curDate, curTime, curSecs;
	if (etime == 0)
	{
		curDate = _sink->get_date();
		curTime = _sink->get_min_time();
		curSecs = _sink->get_secs();

		etime = (uint64_t)curDate * 1000000000 + curTime * 100000 + curSecs;
	}
	else
	{
		//20190807124533900
		curDate = (uint32_t)(etime / 1000000000);
		curTime = (uint32_t)(etime % 1000000000) / 100000;
		curSecs = (uint32_t)(etime % 100000);
	}

	uint32_t endTDate = _base_data_mgr->calcTradingDate(stdPID, curDate, curTime, false);
	uint32_t curTDate = _base_data_mgr->calcTradingDate(stdPID, 0, 0, false);

	bool isToday = (endTDate == curTDate);

	std::string curCode = cInfo._code;
	if (commInfo->isFuture())
	{
		const char* ruleTag = cInfo._ruletag;
		if (strlen(ruleTag) > 0)
			curCode = _hot_mgr->getCustomRawCode(ruleTag, stdPID, endTDate);
	}

	const auto earlier = [](const WTSTickStruct& a, const WTSTickStruct& b) {
		return a.action_date != b.action_date ? a.action_date < b.action_date : a.action_time < b.action_time;
	};

	//比较时间的对象
	WTSTickStruct eTick;
	eTick.action_date = curDate;
	eTick.action_time = curTime * 100000 + curSecs;

	if (isToday)
	{
		auto [block, size] = getRealtimeBlock(_rt_tick_map, "ticks", BT_RT_Ticks, cInfo._exchg, curCode.c_str());
		if (!size)
			return nullptr;
		auto first = block->_ticks;
		auto end = std::upper_bound(first, first + size, eTick, earlier);
		uint32_t cnt = min(static_cast<uint32_t>(end - first), count);
		return cnt ? WTSTickSlice::create(stdCode, end - cnt, cnt) : nullptr;
	}
	else
	{
		thread_local static char key[64] = { 0 };
		fmtutil::format_to(key, "{}-{}", stdCode, endTDate);

		auto it = _his_tick_map.find(key);
		if(it == _his_tick_map.end())
		{
			std::stringstream ss;
			ss << _his_dir << "ticks/" << cInfo._exchg << "/" << endTDate << "/" << curCode << ".dsb";
			std::string filename = ss.str();
			if (!StdFile::exists(filename.c_str()))
				return NULL;

			HisTBlockPair& tBlkPair = _his_tick_map[key];
			StdFile::read_file_content(filename.c_str(), tBlkPair._buffer);
			if (tBlkPair._buffer.size() < sizeof(HisTickBlock))
			{
				pipe_reader_log(_sink,LL_ERROR, "Sizechecking of his tick data file {} failed", filename);
				tBlkPair._buffer.clear();
				return NULL;
			}

			proc_block_data(tBlkPair._buffer, false, true);			
			tBlkPair._block = (HisTickBlock*)tBlkPair._buffer.c_str();
		}
		
		HisTBlockPair& tBlkPair = _his_tick_map[key];
		if (tBlkPair._block == NULL)
			return NULL;

		HisTickBlock* tBlock = tBlkPair._block;

		uint32_t tcnt = (tBlkPair._buffer.size() - sizeof(HisTickBlock)) / sizeof(WTSTickStruct);
		if (tcnt <= 0)
			return NULL;

		auto first = tBlock->_ticks;
		auto end = std::lower_bound(first, first + tcnt, eTick, earlier);
		uint32_t cnt = min(static_cast<uint32_t>(end - first), count);
		return cnt ? WTSTickSlice::create(stdCode, end - cnt, cnt) : nullptr;
	}
}

WTSOrdQueSlice* WtDataReader::readOrdQueSlice(const char* stdCode, uint32_t count, uint64_t etime /* = 0 */)
{
	CodeHelper::CodeInfo cInfo = CodeHelper::extractStdCode(stdCode, _hot_mgr);
	WTSCommodityInfo* commInfo = _base_data_mgr->getCommodity(cInfo._exchg, cInfo._product);
	const char* stdPID = commInfo->getFullPid();

	uint32_t curDate, curTime, curSecs;
	if (etime == 0)
	{
		curDate = _sink->get_date();
		curTime = _sink->get_min_time();
		curSecs = _sink->get_secs();

		etime = (uint64_t)curDate * 1000000000 + curTime * 100000 + curSecs;
	}
	else
	{
		//20190807124533900
		curDate = (uint32_t)(etime / 1000000000);
		curTime = (uint32_t)(etime % 1000000000) / 100000;
		curSecs = (uint32_t)(etime % 100000);
	}

	uint32_t endTDate = _base_data_mgr->calcTradingDate(stdPID, curDate, curTime, false);
	uint32_t curTDate = _base_data_mgr->calcTradingDate(stdPID, 0, 0, false);

	bool isToday = (endTDate == curTDate);

	std::string curCode = cInfo._code;
	if (commInfo->isFuture())
	{
		const char* ruleTag = cInfo._ruletag;
		if (strlen(ruleTag) > 0)
			curCode = _hot_mgr->getCustomRawCode(ruleTag, stdPID, endTDate);
	}

	//比较时间的对象
	WTSOrdQueStruct eTick;
	eTick.action_date = curDate;
	eTick.action_time = curTime * 100000 + curSecs;

	if (isToday)
	{
		auto [block, size] = getRealtimeBlock(_rt_ordque_map, "queue", BT_RT_OrdQueue, cInfo._exchg, curCode.c_str());
		if (!size)
			return nullptr;
		auto first = block->_queues;
		auto end = std::upper_bound(first, first + size, eTick,
			[](const WTSOrdQueStruct& a, const WTSOrdQueStruct& b) {
				return a.action_date != b.action_date ? a.action_date < b.action_date : a.action_time < b.action_time;
			});
		uint32_t cnt = min(static_cast<uint32_t>(end - first), count);
		return cnt ? WTSOrdQueSlice::create(stdCode, end - cnt, cnt) : nullptr;
	}
	else
	{
		thread_local static char key[64] = { 0 };
		fmtutil::format_to(key, "{}-{}", stdCode, endTDate);

		auto it = _his_ordque_map.find(key);
		if (it == _his_ordque_map.end())
		{
			std::stringstream ss;
			ss << _his_dir << "queue/" << cInfo._exchg << "/" << endTDate << "/" << curCode << ".dsb";
			std::string filename = ss.str();
			if (!StdFile::exists(filename.c_str()))
				return NULL;

			HisOrdQueBlockPair& hisBlkPair = _his_ordque_map[key];
			StdFile::read_file_content(filename.c_str(), hisBlkPair._buffer);
			if (hisBlkPair._buffer.size() < sizeof(HisOrdQueBlockV2))
			{
				pipe_reader_log(_sink,LL_ERROR, "历史委托队列数据文件{}大小校验失败", filename);
				hisBlkPair._buffer.clear();
				return NULL;
			}

			HisOrdQueBlockV2* tBlockV2 = (HisOrdQueBlockV2*)hisBlkPair._buffer.c_str();

			if (hisBlkPair._buffer.size() != (sizeof(HisOrdQueBlockV2) + tBlockV2->_size))
			{
				pipe_reader_log(_sink,LL_ERROR, "历史委托队列数据文件{}大小校验失败", filename);
				return NULL;
			}

			//需要解压
			std::string buf = WTSCmpHelper::uncompress_data(tBlockV2->_data, (std::size_t)tBlockV2->_size);

			//将原来的buffer只保留一个头部,并将所有tick数据追加到尾部
			hisBlkPair._buffer.resize(sizeof(HisOrdQueBlock));
			hisBlkPair._buffer.append(buf);
			tBlockV2->_version = BLOCK_VERSION_RAW_V2;

			hisBlkPair._block = (HisOrdQueBlock*)hisBlkPair._buffer.c_str();
		}

		HisOrdQueBlockPair& tBlkPair = _his_ordque_map[key];
		if (tBlkPair._block == NULL)
			return NULL;

		HisOrdQueBlock* tBlock = tBlkPair._block;

		uint32_t tcnt = (tBlkPair._buffer.size() - sizeof(HisOrdQueBlock)) / sizeof(WTSOrdQueStruct);
		if (tcnt <= 0)
			return NULL;

		WTSOrdQueStruct* pTick = std::lower_bound(tBlock->_items, tBlock->_items + (tcnt - 1), eTick, [](const WTSOrdQueStruct& a, const WTSOrdQueStruct& b) {
			if (a.action_date != b.action_date)
				return a.action_date < b.action_date;
			else
				return a.action_time < b.action_time;
		});

		uint32_t eIdx = pTick - tBlock->_items;
		if (pTick->action_date > eTick.action_date || pTick->action_time >= eTick.action_time)
		{
			pTick--;
			eIdx--;
		}

		uint32_t cnt = min(eIdx + 1, count);
		uint32_t sIdx = eIdx + 1 - cnt;
		WTSOrdQueSlice* slice = WTSOrdQueSlice::create(stdCode, tBlock->_items + sIdx, cnt);
		return slice;
	}
}

WTSOrdDtlSlice* WtDataReader::readOrdDtlSlice(const char* stdCode, uint32_t count, uint64_t etime /* = 0 */)
{
	CodeHelper::CodeInfo cInfo = CodeHelper::extractStdCode(stdCode, _hot_mgr);
	WTSCommodityInfo* commInfo = _base_data_mgr->getCommodity(cInfo._exchg, cInfo._product);
	const char* stdPID = commInfo->getFullPid();

	uint32_t curDate, curTime, curSecs;
	if (etime == 0)
	{
		curDate = _sink->get_date();
		curTime = _sink->get_min_time();
		curSecs = _sink->get_secs();

		etime = (uint64_t)curDate * 1000000000 + curTime * 100000 + curSecs;
	}
	else
	{
		//20190807124533900
		curDate = (uint32_t)(etime / 1000000000);
		curTime = (uint32_t)(etime % 1000000000) / 100000;
		curSecs = (uint32_t)(etime % 100000);
	}

	uint32_t endTDate = _base_data_mgr->calcTradingDate(stdPID, curDate, curTime, false);
	uint32_t curTDate = _base_data_mgr->calcTradingDate(stdPID, 0, 0, false);

	bool isToday = (endTDate == curTDate);

	std::string curCode = cInfo._code;
	if (commInfo->isFuture())
	{
		const char* ruleTag = cInfo._ruletag;
		if (strlen(ruleTag) > 0)
			curCode = _hot_mgr->getCustomRawCode(ruleTag, stdPID, endTDate);
	}

	//比较时间的对象
	WTSOrdDtlStruct eTick;
	eTick.action_date = curDate;
	eTick.action_time = curTime * 100000 + curSecs;

	if (isToday)
	{
		auto [block, size] = getRealtimeBlock(_rt_orddtl_map, "orders", BT_RT_OrdDetail, cInfo._exchg, curCode.c_str());
		if (!size)
			return nullptr;
		auto first = block->_details;
		auto end = std::upper_bound(first, first + size, eTick,
			[](const WTSOrdDtlStruct& a, const WTSOrdDtlStruct& b) {
				return a.action_date != b.action_date ? a.action_date < b.action_date : a.action_time < b.action_time;
			});
		uint32_t cnt = min(static_cast<uint32_t>(end - first), count);
		return cnt ? WTSOrdDtlSlice::create(stdCode, end - cnt, cnt) : nullptr;
	}
	else
	{
		thread_local static char key[64] = { 0 };
		fmtutil::format_to(key, "{}-{}", stdCode, endTDate);

		auto it = _his_ordque_map.find(key);
		if (it == _his_ordque_map.end())
		{
			std::stringstream ss;
			ss << _his_dir << "orders/" << cInfo._exchg << "/" << endTDate << "/" << curCode << ".dsb";
			std::string filename = ss.str();
			if (!StdFile::exists(filename.c_str()))
				return NULL;

			HisOrdDtlBlockPair& hisBlkPair = _his_orddtl_map[key];
			StdFile::read_file_content(filename.c_str(), hisBlkPair._buffer);
			if (hisBlkPair._buffer.size() < sizeof(HisOrdDtlBlockV2))
			{
				pipe_reader_log(_sink,LL_ERROR, "历史逐笔委托数据文件{}大小校验失败", filename.c_str());
				hisBlkPair._buffer.clear();
				return NULL;
			}

			HisOrdDtlBlockV2* tBlockV2 = (HisOrdDtlBlockV2*)hisBlkPair._buffer.c_str();

			if (hisBlkPair._buffer.size() != (sizeof(HisOrdDtlBlockV2) + tBlockV2->_size))
			{
				pipe_reader_log(_sink,LL_ERROR, "历史逐笔委托数据文件{}大小校验失败", filename.c_str());
				return NULL;
			}

			//需要解压
			std::string buf = WTSCmpHelper::uncompress_data(tBlockV2->_data, (std::size_t)tBlockV2->_size);

			//将原来的buffer只保留一个头部,并将所有tick数据追加到尾部
			hisBlkPair._buffer.resize(sizeof(HisOrdDtlBlock));
			hisBlkPair._buffer.append(buf);
			tBlockV2->_version = BLOCK_VERSION_RAW_V2;

			hisBlkPair._block = (HisOrdDtlBlock*)hisBlkPair._buffer.c_str();
		}

		HisOrdDtlBlockPair& tBlkPair = _his_orddtl_map[key];
		if (tBlkPair._block == NULL)
			return NULL;

		HisOrdDtlBlock* tBlock = tBlkPair._block;

		uint32_t tcnt = (tBlkPair._buffer.size() - sizeof(HisOrdDtlBlock)) / sizeof(WTSOrdDtlStruct);
		if (tcnt <= 0)
			return NULL;

		WTSOrdDtlStruct* pTick = std::lower_bound(tBlock->_items, tBlock->_items + (tcnt - 1), eTick, [](const WTSOrdDtlStruct& a, const WTSOrdDtlStruct& b) {
			if (a.action_date != b.action_date)
				return a.action_date < b.action_date;
			else
				return a.action_time < b.action_time;
		});

		uint32_t eIdx = pTick - tBlock->_items;
		if (pTick->action_date > eTick.action_date || pTick->action_time >= eTick.action_time)
		{
			pTick--;
			eIdx--;
		}

		uint32_t cnt = min(eIdx + 1, count);
		uint32_t sIdx = eIdx + 1 - cnt;
		WTSOrdDtlSlice* slice = WTSOrdDtlSlice::create(stdCode, tBlock->_items + sIdx, cnt);
		return slice;
	}
}

WTSTransSlice* WtDataReader::readTransSlice(const char* stdCode, uint32_t count, uint64_t etime /* = 0 */)
{
	CodeHelper::CodeInfo cInfo = CodeHelper::extractStdCode(stdCode, _hot_mgr);
	WTSCommodityInfo* commInfo = _base_data_mgr->getCommodity(cInfo._exchg, cInfo._product);
	const char* stdPID = commInfo->getFullPid();

	uint32_t curDate, curTime, curSecs;
	if (etime == 0)
	{
		curDate = _sink->get_date();
		curTime = _sink->get_min_time();
		curSecs = _sink->get_secs();

		etime = (uint64_t)curDate * 1000000000 + curTime * 100000 + curSecs;
	}
	else
	{
		//20190807124533900
		curDate = (uint32_t)(etime / 1000000000);
		curTime = (uint32_t)(etime % 1000000000) / 100000;
		curSecs = (uint32_t)(etime % 100000);
	}

	uint32_t endTDate = _base_data_mgr->calcTradingDate(stdPID, curDate, curTime, false);
	uint32_t curTDate = _base_data_mgr->calcTradingDate(stdPID, 0, 0, false);

	bool isToday = (endTDate == curTDate);

	std::string curCode = cInfo._code;
	if (commInfo->isFuture())
	{
		const char* ruleTag = cInfo._ruletag;
		if (strlen(ruleTag) > 0)
			curCode = _hot_mgr->getCustomRawCode(ruleTag, stdPID, endTDate);
	}

	//比较时间的对象
	WTSTransStruct eTick;
	eTick.action_date = curDate;
	eTick.action_time = curTime * 100000 + curSecs;

	if (isToday)
	{
		auto [block, size] = getRealtimeBlock(_rt_trans_map, "trans", BT_RT_Trnsctn, cInfo._exchg, curCode.c_str());
		if (!size)
			return nullptr;
		auto first = block->_trans;
		auto end = std::upper_bound(first, first + size, eTick,
			[](const WTSTransStruct& a, const WTSTransStruct& b) {
				return a.action_date != b.action_date ? a.action_date < b.action_date : a.action_time < b.action_time;
			});
		uint32_t cnt = min(static_cast<uint32_t>(end - first), count);
		return cnt ? WTSTransSlice::create(stdCode, end - cnt, cnt) : nullptr;
	}
	else
	{
		thread_local static char key[64] = { 0 };
		fmtutil::format_to(key, "{}-{}", stdCode, endTDate);

		auto it = _his_ordque_map.find(key);
		if (it == _his_ordque_map.end())
		{
			std::stringstream ss;
			ss << _his_dir << "trans/" << cInfo._exchg << "/" << endTDate << "/" << curCode << ".dsb";
			std::string filename = ss.str();
			if (!StdFile::exists(filename.c_str()))
				return NULL;

			HisTransBlockPair& hisBlkPair = _his_trans_map[key];
			StdFile::read_file_content(filename.c_str(), hisBlkPair._buffer);
			if (hisBlkPair._buffer.size() < sizeof(HisTransBlockV2))
			{
				pipe_reader_log(_sink,LL_ERROR, "历史逐笔成交数据文件{}大小校验失败", filename.c_str());
				hisBlkPair._buffer.clear();
				return NULL;
			}

			HisTransBlockV2* tBlockV2 = (HisTransBlockV2*)hisBlkPair._buffer.c_str();

			if (hisBlkPair._buffer.size() != (sizeof(HisTransBlockV2) + tBlockV2->_size))
			{
				pipe_reader_log(_sink,LL_ERROR, "历史逐笔成交数据文件{}大小校验失败", filename.c_str());
				return NULL;
			}

			//需要解压
			std::string buf = WTSCmpHelper::uncompress_data(tBlockV2->_data, (std::size_t)tBlockV2->_size);

			//将原来的buffer只保留一个头部,并将所有tick数据追加到尾部
			hisBlkPair._buffer.resize(sizeof(HisTransBlock));
			hisBlkPair._buffer.append(buf);
			tBlockV2->_version = BLOCK_VERSION_RAW_V2;

			hisBlkPair._block = (HisTransBlock*)hisBlkPair._buffer.c_str();
		}

		HisTransBlockPair& tBlkPair = _his_trans_map[key];
		if (tBlkPair._block == NULL)
			return NULL;

		HisTransBlock* tBlock = tBlkPair._block;

		uint32_t tcnt = (tBlkPair._buffer.size() - sizeof(HisTransBlock)) / sizeof(WTSTransStruct);
		if (tcnt <= 0)
			return NULL;

		WTSTransStruct* pTick = std::lower_bound(tBlock->_items, tBlock->_items + (tcnt - 1), eTick, [](const WTSTransStruct& a, const WTSTransStruct& b) {
			if (a.action_date != b.action_date)
				return a.action_date < b.action_date;
			else
				return a.action_time < b.action_time;
		});

		uint32_t eIdx = pTick - tBlock->_items;
		if (pTick->action_date > eTick.action_date || pTick->action_time >= eTick.action_time)
		{
			pTick--;
			eIdx--;
		}

		uint32_t cnt = min(eIdx + 1, count);
		uint32_t sIdx = eIdx + 1 - cnt;
		WTSTransSlice* slice = WTSTransSlice::create(stdCode, tBlock->_items + sIdx, cnt);
		return slice;
	}
}


bool WtDataReader::cacheFinalBarsFromLoader(void* codeInfo, const std::string& key, const char* stdCode, WTSKlinePeriod period)
{
	if (NULL == _loader)
		return false;

	CodeHelper::CodeInfo* cInfo = (CodeHelper::CodeInfo*)codeInfo;

	BarsList& barList = _bars_cache[key];
	barList._code = stdCode;
	barList._period = period;
	barList._exchg = cInfo->_exchg;

	std::string pname;
	switch (period)
	{
	case KP_Minute1: pname = "m1"; break;
	case KP_Minute5: pname = "m5"; break;
	case KP_DAY: pname = "d"; break;
	default: pname = ""; break;
	}

	pipe_reader_log(_sink,LL_INFO, "Reading final bars of {} via extended loader...", stdCode);

	barList._bars.clear();
	// 保留原生语义，显式交付空批次也设置因子，未调用 feeder 时仍为未知。
	bool ret = _loader->loadFinalHisBars(&barList, stdCode, period, [](void* obj, WTSBarStruct* bars, uint32_t count) {
		auto& list = *static_cast<BarsList*>(obj);
		list._factor = 1.0;
		BarHistory::appendBars(&list._bars, bars, count);
	});
	if (ret && !BarHistory::ordered(barList._bars.data(), barList._bars.size(), period == KP_DAY))
	{
		pipe_reader_log(_sink, LL_WARN, "{} duplicate or out-of-order final Loader bars", stdCode);
		ret = false;
	}
	if (ret)
		pipe_reader_log(_sink,LL_INFO, "{} items of back {} data of {} loaded via extended loader", barList._bars.size(), pname.c_str(), stdCode);
	else
	{
		barList._bars.clear();
		barList._factor = DBL_MAX;
	}
	return ret;
}


bool WtDataReader::loadRawBars(const char* code, WTSKlinePeriod period, std::string& buffer)
{
	if (_loader && _loader->loadRawHisBars(&buffer, code, period, BarHistory::appendRaw))
	{
		if (BarHistory::ordered(buffer.data(), buffer.size() / sizeof(WTSBarStruct), period == KP_DAY))
			return true;
		pipe_reader_log(_sink, LL_WARN, "{} duplicate or out-of-order raw Loader bars", code);
	}
	buffer.clear();
	return false;
}

bool WtDataReader::cacheIntegratedBars(void* codeInfo, const std::string& key, const char* stdCode, WTSKlinePeriod period)
{
	CodeHelper::CodeInfo* cInfo = (CodeHelper::CodeInfo*)codeInfo;

	uint32_t curDate = TimeUtils::getCurDate();
	uint32_t curTime = TimeUtils::getCurMin() / 100;

	uint32_t endTDate = _base_data_mgr->calcTradingDate(cInfo->stdCommID(), curDate, curTime, false);

	std::string pname;
	switch (period)
	{
	case KP_Minute1: pname = "min1"; break;
	case KP_Minute5: pname = "min5"; break;
	default: pname = "day"; break;
	}

	BarsList& barList = _bars_cache[key];
	barList._code = stdCode;
	barList._period = period;
	barList._exchg = cInfo->_exchg;

	std::vector<std::vector<WTSBarStruct>*> barsSections;

	uint32_t realCnt = 0;

	//const char* hot_flag = cInfo->isHot() ? FILE_SUF_HOT : FILE_SUF_2ND;
	const char* ruleTag = cInfo->_ruletag;

	//先按照HOT代码进行读取, 如rb.HOT
	std::vector<WTSBarStruct>* hotAy = NULL;
	uint64_t lastHotTime = 0;

	do
	{
		/*
		 *	By Wesley @ 2021.12.20
		 *	本来这里是要先调用_loader->loadRawHisBars从外部加载器读取主力合约数据的
		 *	但是上层会调用一次loadFinalHisBars，这里再调用loadRawHisBars就冗余了，所以直接跳过
		 */

		std::stringstream ss;
		ss << _his_dir << pname << "/" << cInfo->_exchg << "/" << cInfo->_exchg << "." << cInfo->_product << "_" << ruleTag;
		if (cInfo->isExright())
			ss << (cInfo->_exright == 1 ? SUFFIX_QFQ : SUFFIX_HFQ);
		ss << ".dsb";
		std::string filename = ss.str();
		if (!StdFile::exists(filename.c_str()))
			break;

		std::string content;
		StdFile::read_file_content(filename.c_str(), content);
		if (content.size() < sizeof(HisKlineBlock))
		{
			pipe_reader_log(_sink, LL_ERROR, "历史K线数据文件{}大小校验失败", filename);
			break;
		}
		if (!proc_block_data(content, true, false) || content.empty() || content.size() % sizeof(WTSBarStruct))
			break;

		uint32_t barcnt = content.size() / sizeof(WTSBarStruct);

		hotAy = new std::vector<WTSBarStruct>();
		hotAy->resize(barcnt);
		memcpy(hotAy->data(), content.data(), content.size());

		if (period != KP_DAY)
			lastHotTime = hotAy->at(barcnt - 1).time;
		else
			lastHotTime = hotAy->at(barcnt - 1).date;

		pipe_reader_log(_sink, LL_INFO, "{} items of back {} data of wrapped contract {} directly loaded", barcnt, pname.c_str(), stdCode);
	} while (false);
	

	HotSections secs;
	if (strlen(ruleTag) > 0)
	{
		if (!_hot_mgr->splitCustomSections(ruleTag, cInfo->stdCommID(), 19900102, endTDate, secs))
			return false;
	}

	if (secs.empty())
		return false;

	//根据复权类型确定基础因子
	//如果是前复权，则历史数据会变小，以最后一个复权因子为基础因子
	//如果是后复权，则新数据会变大，基础因子为1
	double baseFactor = 1.0;
	if (cInfo->_exright == 1)
		baseFactor = secs.back()._factor;
	else if (cInfo->_exright == 2)
		barList._factor = secs.back()._factor;

	bool bAllCovered = false;
	for (auto it = secs.rbegin(); it != secs.rend(); it++)
	{
		const HotSection& hotSec = *it;
		const char* curCode = hotSec._code.c_str();
		uint32_t rightDt = hotSec._e_date;
		uint32_t leftDt = hotSec._s_date;

		//要先将日期转换为边界时间
		WTSBarStruct sBar, eBar;
		if (period != KP_DAY)
		{
			uint64_t sTime = _base_data_mgr->getBoundaryTime(cInfo->stdCommID(), leftDt, false, true);
			uint64_t eTime = _base_data_mgr->getBoundaryTime(cInfo->stdCommID(), rightDt, false, false);

			sBar.date = leftDt;
			sBar.time = ((uint32_t)(sTime / 10000) - 19900000) * 10000 + (uint32_t)(sTime % 10000);

			if (sBar.time < lastHotTime)	//如果边界时间小于主力的最后一根Bar的时间, 说明已经有交叉了, 则不需要再处理了
			{
				bAllCovered = true;
				sBar.time = lastHotTime + 1;
			}

			eBar.date = rightDt;
			eBar.time = ((uint32_t)(eTime / 10000) - 19900000) * 10000 + (uint32_t)(eTime % 10000);

			if (eBar.time <= lastHotTime)	//右边界时间小于最后一条Hot时间, 说明全部交叉了, 没有再找的必要了
				break;
		}
		else
		{
			sBar.date = leftDt;
			if (sBar.date < lastHotTime)	//如果边界时间小于主力的最后一根Bar的时间, 说明已经有交叉了, 则不需要再处理了
			{
				bAllCovered = true;
				sBar.date = (uint32_t)lastHotTime + 1;
			}

			eBar.date = rightDt;

			if (eBar.date <= lastHotTime)
				break;
		}

		/*
		 *	By Wesley @ 2021.12.20
		 *	先从extloader读取分月合约的K线数据
		 *	如果没有读到，再从文件读取
		 */
		bool bLoaded = false;
		std::string buffer;
		if (NULL != _loader)
		{
			std::string wCode = fmt::format("{}.{}.{}", cInfo->_exchg, cInfo->_product, (char*)curCode + strlen(cInfo->_product));
			bLoaded = loadRawBars(wCode.c_str(), period, buffer);
		}

		if (!bLoaded)
		{
			std::stringstream ss;
			ss << _his_dir << pname << "/" << cInfo->_exchg << "/" << curCode << ".dsb";
			std::string filename = ss.str();
			if (!StdFile::exists(filename.c_str()))
				continue;

			std::string content;
			StdFile::read_file_content(filename.c_str(), content);
			if (content.size() < sizeof(HisKlineBlock))
			{
				pipe_reader_log(_sink, LL_ERROR, "Sizechecking of his dta file {} failed", filename.c_str());
				return false;
			}
			if (!proc_block_data(content, true, false) || content.size() % sizeof(WTSBarStruct))
				break;
			buffer.swap(content);
		}
		
		if(buffer.empty())
			break;

		uint32_t barcnt = buffer.size() / sizeof(WTSBarStruct);

		WTSBarStruct* firstBar = (WTSBarStruct*)buffer.data();

		WTSBarStruct* pBar = std::lower_bound(firstBar, firstBar + (barcnt - 1), sBar, [period](const WTSBarStruct& a, const WTSBarStruct& b) {
			if (period == KP_DAY)
			{
				return a.date < b.date;
			}
			else
			{
				return a.time < b.time;
			}
		});

		uint32_t sIdx = pBar - firstBar;
		if ((period == KP_DAY && pBar->date < sBar.date) || (period != KP_DAY && pBar->time < sBar.time))	//早于边界时间
		{
			//早于边界时间, 说明没有数据了, 因为lower_bound会返回大于等于目标位置的数据
			continue;
		}

		pBar = std::lower_bound(firstBar + sIdx, firstBar + (barcnt - 1), eBar, [period](const WTSBarStruct& a, const WTSBarStruct& b) {
			if (period == KP_DAY)
			{
				return a.date < b.date;
			}
			else
			{
				return a.time < b.time;
			}
		});
		uint32_t eIdx = pBar - firstBar;
		if ((period == KP_DAY && pBar->date > eBar.date) || (period != KP_DAY && pBar->time > eBar.time))
		{
			pBar--;
			eIdx--;
		}

		if (eIdx < sIdx)
			continue;

		uint32_t curCnt = eIdx - sIdx + 1;

		if(cInfo->isExright())
		{	
			double factor = hotSec._factor / baseFactor;
			for (uint32_t idx = sIdx; idx <= eIdx; idx++)
			{
				firstBar[idx].open *= factor;
				firstBar[idx].high *= factor;
				firstBar[idx].low *= factor;
				firstBar[idx].close *= factor;

				if (_adjust_flag & 1)
					firstBar[idx].vol /= factor;

				if (_adjust_flag & 2)
					firstBar[idx].money *= factor;

				if (_adjust_flag & 4)
				{
					firstBar[idx].hold /= factor;
					firstBar[idx].add /= factor;
				}
			}
		}		

		std::vector<WTSBarStruct>* tempAy = new std::vector<WTSBarStruct>();
		tempAy->resize(curCnt);
		memcpy(tempAy->data(), &firstBar[sIdx], sizeof(WTSBarStruct)*curCnt);
		realCnt += curCnt;

		barsSections.emplace_back(tempAy);

		if (bAllCovered)
			break;
	}

	if (hotAy)
	{
		barsSections.emplace_back(hotAy);
		realCnt += hotAy->size();
	}

	if (realCnt > 0)
	{
		barList._bars.resize(realCnt);

		uint32_t curIdx = 0;
		for (auto it = barsSections.rbegin(); it != barsSections.rend(); it++)
		{
			std::vector<WTSBarStruct>* tempAy = *it;
			memcpy(barList._bars.data() + curIdx, tempAy->data(), tempAy->size() * sizeof(WTSBarStruct));
			curIdx += tempAy->size();
			delete tempAy;
		}
		barsSections.clear();
	}

	pipe_reader_log(_sink,LL_INFO, "{} items of back {} data of {} cached", realCnt, pname.c_str(), stdCode);

	return true;
}

namespace
{
	bool readBarFile(const std::string& path, WTSKlinePeriod period, std::string& content, IDataReaderSink* sink, bool cash)
	{
		try
		{
			if (!StdFile::exists(path.c_str()))
				return false;
			StdFile::read_file_content(path.c_str(), content);
			if (content.size() < sizeof(BlockHeader))
				return false;
			auto header = reinterpret_cast<const BlockHeader*>(content.data());
			auto kind = period == KP_DAY ? BT_HIS_Day : (period == KP_Minute1 ? BT_HIS_Minute1 : BT_HIS_Minute5);
			if (memcmp(header->_blk_flag, BLK_FLAG, FLAG_SIZE) || header->_type != kind
				|| header->_version < BLOCK_VERSION_RAW || header->_version > BLOCK_VERSION_CMP_V2
				|| (header->is_compressed() && content.size() < sizeof(BlockHeaderV2))
				|| !proc_block_data(content, true, false) || content.empty() || content.size() % sizeof(WTSBarStruct))
				return false;
			if (cash && !BarHistory::filterArchive(content, period == KP_DAY))
			{
				pipe_reader_log(sink, LL_ERROR, "{} duplicate or out-of-order DSB bars", path);
				return false;
			}
			return !content.empty();
		}
		catch (const std::exception& error)
		{
			pipe_reader_log(sink, LL_WARN, "Cannot read {}: {}", path, error.what());
			return false;
		}
	}
}

bool WtDataReader::readRawBars(BarsList& list, const std::string& rawCode, const std::string& path,
	uint32_t limit, std::string& buffer)
{
	if (list._archive_limit == UINT_MAX && loadRawBars(rawCode.c_str(), list._period, buffer))
		return !buffer.empty();

	buffer.clear();
	if (limit)
		list._archive_limit = 0;
	return readBarFile(path, list._period, buffer, _sink, limit != 0);
}

bool WtDataReader::cacheAdjustedStkBars(void* codeInfo, const std::string& key, const char* stdCode, WTSKlinePeriod period, uint32_t limit)
{
	CodeHelper::CodeInfo* cInfo = (CodeHelper::CodeInfo*)codeInfo;

	auto& list = _bars_cache[key];
	const bool daily = period == KP_DAY;
	const char* pname = daily ? "day" : period == KP_Minute1 ? "min1" : "min5";
	const auto path = _his_dir + pname + "/" + cInfo->_exchg + "/" + cInfo->_code;
	const auto raw = fmt::format("{}.{}.{}", cInfo->_exchg, cInfo->_product, cInfo->_code);

	// 沪深前复权随基准日变化，旧的预复权文件没有基准日，必须从原价重算。
	const bool cash = BarHistory::isCashEquity(cInfo->_exchg, cInfo->_product);
	const auto today = _sink->get_date();
	std::vector<WTSBarStruct> history;
	std::string buffer;
	const char suffix = cInfo->isForwardAdj() ? SUFFIX_QFQ : SUFFIX_HFQ;
	if (!(cash && cInfo->isForwardAdj()) && readBarFile(path + suffix + ".dsb", period, buffer, _sink, cash))
	{
		history.resize(buffer.size() / sizeof(WTSBarStruct));
		memcpy(history.data(), buffer.data(), buffer.size());
	}
	const uint64_t covered = history.empty() ? 0 : BarHistory::label(history.back(), daily);
	buffer.clear();
	if (readRawBars(list, raw, path + ".dsb", limit, buffer))
	{
		const auto first = reinterpret_cast<const WTSBarStruct*>(buffer.data());
		const auto end = first + buffer.size() / sizeof(WTSBarStruct);
		auto it = std::upper_bound(first, end, covered, [daily](uint64_t stamp, const WTSBarStruct& row) {
			return stamp < BarHistory::label(row, daily);
		});
		const bool local = list._archive_limit != UINT_MAX;
		const bool unadjusted = !cash && getAdjFactors(cInfo->_code, cInfo->_exchg, cInfo->_product).empty();
		const auto prefix = history.size();
		bool invalid = false;
		// 从尾部回溯，只有成功复权且早于今天的行才抵扣历史根数。
		for (auto cursor = end; cursor != it && (!local || list._archive_limit < limit); )
		{
			auto row = *--cursor;
			if (!unadjusted && !adjustStockBar(row, raw, cInfo->_exright))
			{
				invalid = true;
				continue;
			}
			history.emplace_back(row);
			if (local && row.date < today)
				++list._archive_limit;
		}
		std::reverse(history.begin() + prefix, history.end());
		if (invalid)
			pipe_reader_log(_sink, LL_WARN, "Skipped bars with invalid or missing adjustment factors for {}", stdCode);
	}
	if (list._archive_limit != UINT_MAX)
	{
		auto end = std::lower_bound(history.begin(), history.end(), today,
			[](const WTSBarStruct& bar, uint32_t day) { return bar.date < day; });
		list._archive_limit = std::min(limit, static_cast<uint32_t>(end - history.begin()));
		history.erase(history.begin(), end - list._archive_limit);
	}
	if (history.empty())
		return false;
	list._bars.swap(history);
	pipe_reader_log(_sink, LL_INFO, "{} items of back {} data of {} cached", list._bars.size(), pname, stdCode);
	return true;
}

bool WtDataReader::cacheHisBarsFromFile(void* codeInfo, const std::string& key, const char* stdCode, WTSKlinePeriod period, uint32_t limit)
{
	CodeHelper::CodeInfo* cInfo = (CodeHelper::CodeInfo*)codeInfo;
	WTSCommodityInfo* commInfo = _base_data_mgr->getCommodity(cInfo->_exchg, cInfo->_product);
	std::string pname;
	switch (period)
	{
	case KP_Minute1: pname = "min1"; break;
	case KP_Minute5: pname = "min5"; break;
	default: pname = "day"; break;
	}

	BarsList& barList = _bars_cache[key];
	barList._code = stdCode;
	barList._period = period;
	barList._exchg = cInfo->_exchg;

	const char* ruleTag = cInfo->_ruletag;
	if (strlen(ruleTag) > 0)
	{
		//如果是读取期货主力连续数据
		return cacheIntegratedBars(cInfo, key, stdCode, period);
	}
	const auto stem = _his_dir + pname + "/" + cInfo->_exchg + "/" + cInfo->_code;
	const auto path = stem + ".dsb";
	// 历史不足时可能同日补档。完整读过的短文件未变化时，避免每次重解压和复权。
	if (limit)
	{
		auto stamp = [](const std::string& file) -> BarsList::FileStamp {
			std::error_code ec;
			const auto modified = std::filesystem::last_write_time(file, ec);
			if (ec)
				return {};
			const auto size = std::filesystem::file_size(file, ec);
			return ec ? BarsList::FileStamp{} : BarsList::FileStamp{size, modified.time_since_epoch().count()};
		};
		const auto files = std::make_pair(stamp(path),
			cInfo->isBackwardAdj() ? stamp(stem + SUFFIX_HFQ + ".dsb") : BarsList::FileStamp{});
		if (barList._archive_limit != UINT_MAX && files != decltype(files){} && files == barList._short_files)
			return true;
		barList._short_files = files;
	}

	if (cInfo->isExright() && (commInfo->isStock() || BarHistory::isCashEquity(cInfo->_exchg, cInfo->_product)))
	{
		const bool loaded = cacheAdjustedStkBars(cInfo, key, stdCode, period, limit);
		if (!loaded || barList._archive_limit >= limit)
			barList._short_files = {};
		return loaded;
	}

	std::string buffer;
	if (!readRawBars(barList, stdCode, path, limit, buffer))
	{
		barList._short_files = {};
		return false;
	}
	const auto first = reinterpret_cast<const WTSBarStruct*>(buffer.data());
	auto begin = first;
	const auto end = first + buffer.size() / sizeof(WTSBarStruct);
	if (barList._archive_limit != UINT_MAX)
	{
		const auto today = _sink->get_date();
		const auto prior = std::lower_bound(first, end, today,
			[](const WTSBarStruct& bar, uint32_t day) { return bar.date < day; });
		barList._archive_limit = std::min(limit, static_cast<uint32_t>(prior - first));
		begin = prior - barList._archive_limit;
		if (barList._archive_limit >= limit)
			barList._short_files = {};
	}
	barList._bars.assign(begin, end);
	pipe_reader_log(_sink, LL_INFO, "{} items of back {} data of {} cached", barList._bars.size(), pname.c_str(), stdCode);
	return true;
}

WTSKlineSlice* WtDataReader::readKlineSlice(const char* stdCode, WTSKlinePeriod period, uint32_t count, uint64_t etime /* = 0 */)
{
	CodeHelper::CodeInfo cInfo = CodeHelper::extractStdCode(stdCode, _hot_mgr);
	auto commodity = _base_data_mgr->getCommodity(cInfo._exchg, cInfo._product);
	if (!count || !commodity)
		return nullptr;
	const bool cash = (period == KP_Minute1 || period == KP_Minute5 || period == KP_DAY)
		&& BarHistory::isCashEquity(cInfo._exchg, cInfo._product);
	const char* stdPID = cInfo.stdCommID();

	thread_local static char key[64] = { 0 };
	fmtutil::format_to(key, "{}#{}", stdCode, period);
	auto it = _bars_cache.find(key);
	const bool newSubscription = it == _bars_cache.end();
	// 指定截止时间时需要从完整历史序列定位，而非截取文件末尾。
	const auto today = _sink->get_date();
	const uint32_t historyCount = cash && etime ? UINT_MAX : count;
	if ((newSubscription && !cacheFinalBarsFromLoader(&cInfo, key, stdCode, period))
		|| (!newSubscription && it->second._archive_limit < historyCount))
		cacheHisBarsFromFile(&cInfo, key, stdCode, period, cash ? historyCount : 0);

	uint32_t curDate, curTime;
	if (etime == 0)
	{
		curDate = _sink->get_date();
		curTime = _sink->get_min_time();
		etime = (uint64_t)curDate * 10000 + curTime;
	}
	else
	{
		curDate = (uint32_t)(etime / 10000);
		curTime = (uint32_t)(etime % 10000);
	}

	uint32_t endTDate = _base_data_mgr->calcTradingDate(stdPID, curDate, curTime, false);
	uint32_t curTDate = _base_data_mgr->calcTradingDate(stdPID, 0, 0, false);

	BarsList& barsList = _bars_cache[key];
	WTSKlineSlice* slice = WTSKlineSlice::create(stdCode, period, 1);
	auto& history = barsList._bars;
	auto historyEnd = history.end();
	WTSBarStruct* realtime = nullptr;
	uint32_t rtCnt = 0;

	//是否包含当天的
	bool bHasToday = cash ? curDate == today : endTDate == curTDate;
	if (cash && commodity->getSessionInfo() && !barsList._closes)
	{
		auto& slots = _session_closes[fmt::format("{}#{}", stdPID, period)];
		if (slots.empty())
			slots = BarHistory::sessionCloses(commodity->getSessionInfo(),
				period == KP_DAY ? 0 : period == KP_Minute1 ? 1 : 5);
		barsList._closes = &slots;
	}
	// 首次查询可能是 SEL 的历史快照，通知游标始终按实时时钟初始化。
	if (barsList._closes && !barsList._notified_through)
		barsList._notified_through = uint64_t(today) * 10000 + _sink->get_min_time();
	if (cash)
	{
		// 日线标签是零点，历史快照在当天收盘前不能读到当天收盘价。
		const auto cutoff = period == KP_DAY && barsList._closes && !barsList._closes->empty()
			&& curTime < barsList._closes->back() ? uint64_t(curDate) * 10000 - 1 : etime;
		historyEnd = std::upper_bound(history.begin(), history.end(), cutoff,
			[period](uint64_t stamp, const WTSBarStruct& row) { return stamp < BarHistory::label(row, period == KP_DAY); });
	}

	//By Wesley @ 2022.05.28
	//不需要区分是否是期货了
	const char* ruleTag = cInfo._ruletag;
	if (strlen(ruleTag) > 0)
	{
		barsList._raw_code = _hot_mgr->getCustomRawCode(ruleTag, stdPID, curTDate);
		pipe_reader_log(_sink, LL_INFO, "{} contract on {} confirmed: {} -> {}", ruleTag, curTDate, stdCode, barsList._raw_code.c_str());
	}
	else
	{
		barsList._raw_code = cInfo._code;
	}

	if (bHasToday)
	{
		WTSBarStruct bar;
		bar.date = curDate;
		bar.time = (curDate - 19900000) * 10000 + curTime;

		const char* curCode = barsList._raw_code.c_str();

		//读取实时的
		auto [block, size] = getRTKlineBlock(cInfo._exchg, curCode, period, barsList._closes != nullptr);
		if (barsList._closes && size)
		{
			const auto raw = barsList._code.substr(0, barsList._code.size() - (cInfo.isExright() ? 1 : 0));
			auto& rows = barsList._adjusted_realtime;
			rows.clear();
			for (auto i = size; i && rows.size() < count; --i)
			{
				auto row = block->_bars[i - 1];
				const auto stamp = BarHistory::label(row, false);
				if (row.date != curDate || stamp > etime || !BarHistory::valid(row, false)
					|| !std::binary_search(barsList._closes->begin(), barsList._closes->end(), stamp % 10000))
					continue;
				if (adjustStockBar(row, raw, cInfo._exright))
					rows.push_back(row);
			}
			std::reverse(rows.begin(), rows.end());
			realtime = rows.data();
			rtCnt = static_cast<uint32_t>(rows.size());
			if (rtCnt)
				historyEnd = std::lower_bound(history.begin(), historyEnd, curDate,
					[](const WTSBarStruct& item, uint32_t day) { return item.date < day; });
		}
		else if (size)
		{
			auto first = block->_bars;
			auto end = std::upper_bound(first, first + size, bar,
				[](const WTSBarStruct& a, const WTSBarStruct& b) { return a.time < b.time; });
			auto available = static_cast<uint32_t>(end - first);
			rtCnt = min(available, count);
			if (newSubscription)
				barsList._rt_cursor = available ? available - 1 : UINT_MAX;
			realtime = end - rtCnt;
			// 连续合约等保留原生历史因子，后复权不修改文件映射或历史缓存。
			if (rtCnt && cInfo.isBackwardAdj())
			{
				const double factor = realtimeBackFactor(barsList, curTDate);
				if (factor == DBL_MAX)
				{
					pipe_reader_log(_sink, LL_WARN, "Missing back adjustment factor for {}", stdCode);
					rtCnt = 0;
				}
				else
				{
					auto& snapshot = barsList._adjusted_realtime;
					snapshot.assign(realtime, end);
					for (auto& row : snapshot)
					{
						row.open *= factor;
						row.high *= factor;
						row.low *= factor;
						row.close *= factor;
					}
					realtime = snapshot.data();
				}
			}
		}
	}

	const auto hisCnt = std::min(count - rtCnt, static_cast<uint32_t>(historyEnd - history.begin()));
	if (hisCnt)
		slice->appendBlock(&*(historyEnd - hisCnt), hisCnt);
	if (rtCnt)
		slice->appendBlock(realtime, rtCnt);

	pipe_reader_log(_sink, LL_DEBUG, "His {} bars of {} loaded, {} from history, {} from realtime", PERIOD_NAME[period], stdCode, hisCnt, rtCnt);
	return slice;
}

template<class Block, class Item>
std::pair<Block*, uint32_t> WtDataReader::getRealtimeBlock(
	wt_hashmap<std::string, RealtimeBlock<Block, Item>>& files,
	const char* subdir, BlockType kind, const char* exchg, const char* code, bool checkFormat)
{
	const auto path = fmt::format("{}{}/{}/{}.dmb", _rt_dir, subdir, exchg, code);
	if (!StdFile::exists(path.c_str()))
		return {};

	auto& entry = files[fmt::format("{}.{}", exchg, code)];
	// 兼容旧头的分钟映射仅供本轮使用，下一次按文件路径重开，以识别同名替换。
	if (!entry._block || entry._last_cap != entry._block->_capacity
		|| (checkFormat && entry._block->_date != _sink->get_date()))
	{
		entry = {};
		auto file = std::make_shared<BoostMappingFile>();
		try
		{
			if (!file->map(path.c_str(), boost::interprocess::read_only, boost::interprocess::read_only)
				|| file->size() < sizeof(Block))
				return {};
		}
		catch (const boost::interprocess::interprocess_exception&)
		{
			return {};
		}
		entry._block = static_cast<Block*>(file->addr());
		entry._last_cap = entry._block->_capacity;
		entry._file = std::move(file);
	}

	uint32_t size;
	if (!entry.readSize(kind, size, checkFormat))
	{
		// 拒绝旧日期或无效的头部时立即解除映射，避免阻挡 Windows 回收旧文件。
		entry = {};
		return {};
	}
	return {entry._block, size};
}

std::pair<RTKlineBlock*, uint32_t> WtDataReader::getRTKlineBlock(const char* exchg, const char* code, WTSKlinePeriod period, bool checkFormat)
{
	if (period != KP_Minute1 && period != KP_Minute5)
		return {};
	const bool minute = period == KP_Minute1;
	auto& files = minute ? _rt_min1_map : _rt_min5_map;
	auto result = getRealtimeBlock(files, minute ? "min1" : "min5", minute ? BT_RT_Minute1 : BT_RT_Minute5,
		exchg, code, checkFormat);
	if (checkFormat && result.first)
	{
		// 可复用旧头，但整份文件仍是昨日数据时必须解映射，允许 Writer 换文件。
		const auto day = _sink->get_date();
		const auto rows = result.first->_bars;
		if (result.first->_date != day && std::none_of(rows, rows + result.second,
			[day](const WTSBarStruct& bar) { return bar.date == day && BarHistory::valid(bar, false); }))
		{
			files.erase(fmt::format("{}.{}", exchg, code));
			return {};
		}
	}
	return result;
}

bool WtDataReader::adjustStockBar(WTSBarStruct& bar, const std::string& raw, uint8_t adjustment)
{
	if (!adjustment)
		return true;
	auto it = _adj_factors.find(raw);
	if (it == _adj_factors.end())
	{
		auto info = CodeHelper::extractStdCode(raw.c_str(), _hot_mgr);
		getAdjFactors(info._code, info._exchg, info._product);
		it = _adj_factors.find(raw);
	}
	if (it == _adj_factors.end() || it->second.empty())
		return false;
	const auto& factors = it->second;
	const auto day = _sink->get_date();
	const auto base = adjustment == 1 ? BarHistory::factorAt(factors, day) : 1.;
	return BarHistory::adjustStockBar(bar, BarHistory::factorAt(factors, bar.date), base, _adjust_flag);
}

double WtDataReader::realtimeBackFactor(const BarsList& bars, uint32_t day)
{
	auto info = CodeHelper::extractStdCode(bars._code.c_str(), _hot_mgr);
	auto commodity = _base_data_mgr->getCommodity(info._exchg, info._product);
	double factor = bars._factor;
	const bool cash = BarHistory::isCashEquity(info._exchg, info._product);
	if (commodity && (commodity->isStock() || cash))
	{
		const auto& factors = getAdjFactors(info._code, info._exchg, info._product);
		factor = !cash && factors.empty() ? 1.0 : BarHistory::factorAt(factors, day);
	}
	return std::isfinite(factor) && factor > 0 ? factor : DBL_MAX;
}

void WtDataReader::onMinuteEnd(uint32_t uDate, uint32_t uTime, uint32_t endTDate /* = 0 */)
{
	//这里应该触发检查
	uint64_t nowTime = (uint64_t)uDate * 10000 + uTime;
	if (nowTime <= _last_time)
		return;

	for (auto& item : _bars_cache)
	{
		auto& list = item.second;
		if (list._period == KP_DAY || list._raw_code.empty())
			continue;

		auto [block, n] = getRTKlineBlock(list._exchg.c_str(), list._raw_code.c_str(), list._period,
			list._closes != nullptr);
		uint32_t i = list._rt_cursor == UINT_MAX || list._rt_cursor >= n ? 0 : list._rt_cursor + 1;
		// 同名替换可使相同行号指向更新的分钟，按已通知时间重新定位。
		if (list._closes && i && BarHistory::label(block->_bars[i - 1], false) > list._notified_through)
			i = 0;
		if (i >= n)
			continue;

		auto info = CodeHelper::extractStdCode(list._code.c_str(), _hot_mgr);
		const auto raw = list._code.substr(0, list._code.size() - (info.isExright() ? 1 : 0));
		for (; i < n; ++i)
		{
			auto bar = block->_bars[i];
			const auto stamp = BarHistory::label(bar, false);
			if (stamp > nowTime)
				break;
			if (list._closes)
			{
				// Writer 可能先增长 size。未完成的尾行不能推进通知游标。
				const bool valid = BarHistory::valid(bar, false);
				if (!valid && i + 1 == n)
					break;
				if (stamp <= list._notified_through || bar.date != uDate || !valid
					|| !std::binary_search(list._closes->begin(), list._closes->end(), stamp % 10000))
				{
					list._rt_cursor = i;
					continue;
				}
				if (!adjustStockBar(bar, raw, info._exright))
				{
					pipe_reader_log(_sink, LL_WARN, "Missing adjustment factor for {}", list._code);
					break;
				}
				list._notified_through = stamp;
			}
			else if (info.isBackwardAdj())
			{
				const auto factor = realtimeBackFactor(list, uDate);
				if (factor == DBL_MAX)
					break;
				bar.open *= factor;
				bar.high *= factor;
				bar.low *= factor;
				bar.close *= factor;
			}
			list._rt_cursor = i;
			// WtDtMgr::NotifyItem 在 on_bar 内按值复制，Reader 无需另存一份。
			_sink->on_bar(list._code.c_str(), list._period, &bar);
		}
	}

	if (_sink)
		_sink->on_all_bar_updated(uTime);

	_last_time = nowTime;
}

double WtDataReader::getAdjFactorByDate(const char* stdCode, uint32_t date /* = 0 */)
{
	auto info = CodeHelper::extractStdCode(stdCode, _hot_mgr);
	auto commodity = _base_data_mgr->getCommodity(info._exchg, info._product);
	const bool cash = BarHistory::isCashEquity(info._exchg, info._product);
	if (!commodity || (!commodity->isStock() && !cash))
		return 1.0;
	const auto factor = BarHistory::factorAt(getAdjFactors(info._code, info._exchg, info._product), date);
	return (cash || factor > 0) ? factor : 1.0;
}

const WtDataReader::AdjFactorList& WtDataReader::getAdjFactors(const char* code, const char* exchg, const char* pid)
{
	const auto key = fmt::format("{}.{}.{}", exchg, pid, code);
	auto it = _adj_factors.find(key);
	if (it != _adj_factors.end())
		return it->second;
	if (_loader)
	{
		AdjFactorMap pending;
		if (_loader->loadAdjFactors(&pending, key.c_str(), BarHistory::collectFactors<AdjFactorMap>))
			_adj_factors[key].swap(pending[key]);
	}
	return _adj_factors[key];
}