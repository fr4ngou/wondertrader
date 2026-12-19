#include "WtDataReader.h"
#include "../Includes/IBaseDataMgr.h"
#include "../Includes/WTSContractInfo.hpp"
#include "../Includes/WTSDataDef.hpp"
#include "../Includes/WTSSessionInfo.hpp"
#include "../Share/CodeHelper.hpp"
#include "../Share/BarHistory.hpp"
#include "../Share/StdUtils.hpp"
#include <algorithm>
#include <cmath>

extern bool proc_block_data(std::string&, bool, bool);

namespace
{
	using BarHistory::label;
	using BarHistory::valid;
	using BarHistory::FirstDate;

	uint32_t realtimeSize(RTKlineBlock* block, size_t length, WTSKlinePeriod period)
	{
		if (!block || length < sizeof(RTKlineBlock) || memcmp(block->_blk_flag, BLK_FLAG, FLAG_SIZE)
			|| block->_version != BLOCK_VERSION_RAW_V2
			|| block->_type != (period == KP_Minute1 ? BT_RT_Minute1 : BT_RT_Minute5)
			|| block->_capacity > (length - sizeof(RTKlineBlock)) / sizeof(WTSBarStruct))
			return 0;
		auto size = block->_size;
		return size <= block->_capacity ? size : 0;
	}

	// 标签为北京时间 YYYYMMDDhhmm，日线使用零点标签、收盘时间判可见性。
	struct Window
	{
		std::vector<uint64_t> labels;
		uint64_t first = 0, last = 0;
	};

	Window plan(IBaseDataMgr* base, WTSCommodityInfo* commodity, uint32_t step, uint32_t count,
		uint64_t cutoff, uint64_t now)
	{
		Window window;
		auto session = commodity->getSessionInfo();
		// WT 分钟标签以 1990 年为基准。限制异常根数的回溯，休市日仍由原生交易日历判断。
		if (!session || !count || cutoff / 10000 < FirstDate)
			return window;
		const auto slots = BarHistory::sessionCloses(session, step);
		uint32_t day = uint32_t(cutoff / 10000);
		// 即使每天都开市也无法满足时，避免为异常 count 枚举数百万个标签。
		if (slots.empty() || count > (day / 10000 - FirstDate / 10000 + 1) * 366ULL * slots.size())
			return window;
		auto trading = [&](uint32_t d) { return !base->isHoliday(commodity->getFullPid(), d); };
		for (; day >= FirstDate && window.labels.size() <= count; day = TimeUtils::getNextDate(day, -1))
		{
			if (!trading(day))
				continue;
			uint64_t midnight = uint64_t(day) * 10000;
			for (auto it = slots.rbegin(); it != slots.rend() && window.labels.size() <= count; ++it)
				if (midnight + *it <= cutoff)
					window.labels.push_back(midnight + (step ? *it : 0));
		}
		if (window.labels.empty())
			return window;
		window.first = window.labels.back();
		if (window.labels.size() > count)
			window.labels.pop_back();
		std::reverse(window.labels.begin(), window.labels.end());
		window.last = window.labels.back();
		// 右侧最多预取下一根已经闭合的交易线，不能越过可见时钟。
		for (day = uint32_t(window.last / 10000); day <= now / 10000;
			day = TimeUtils::getNextDate(day))
		{
			if (!trading(day))
				continue;
			uint64_t midnight = uint64_t(day) * 10000;
			for (auto t : slots)
			{
				auto next = midnight + (step ? t : 0);
				if (next > window.last)
				{
					if (midnight + t <= now)
						window.last = next;
					return window;
				}
			}
		}
		return window;
	}

	void readArchive(const std::string& path, WTSKlinePeriod period, std::vector<WTSBarStruct>& bars)
	{
		std::string content;
		if (!StdFile::exists(path.c_str()))
			return;
		StdFile::read_file_content(path.c_str(), content);
		if (content.size() < sizeof(BlockHeaderV2))
			return;
		auto header = reinterpret_cast<const BlockHeader*>(content.data());
		auto kind = period == KP_DAY ? BT_HIS_Day : (period == KP_Minute1 ? BT_HIS_Minute1 : BT_HIS_Minute5);
		if (memcmp(header->_blk_flag, BLK_FLAG, FLAG_SIZE) || header->_type != kind
			|| (header->_version != BLOCK_VERSION_RAW_V2 && header->_version != BLOCK_VERSION_CMP_V2)
			|| !proc_block_data(content, true, false) || content.size() % sizeof(WTSBarStruct))
			return;
		bars.resize(content.size() / sizeof(WTSBarStruct));
		if (!bars.empty())
			memcpy(bars.data(), content.data(), content.size());
		for (size_t i = 1; i < bars.size(); ++i)
			if (label(bars[i-1], period == KP_DAY) >= label(bars[i], period == KP_DAY))
			{
				bars.clear();
				break;
			}
	}
}

bool WtDataReader::adjustRangeBar(WTSBarStruct& bar, const std::string& raw, uint8_t adjustment)
{
	if (!adjustment)
		return true;
	auto it = _adj_factors.find(raw);
	if (it == _adj_factors.end() || it->second.empty())
		return false;
	const auto& factors = it->second;
	auto after = std::upper_bound(factors.begin(), factors.end(), bar.date,
		[](uint32_t date, const AdjFactor& f) { return date < f._date; });
	if (after == factors.begin())
		return false;
	double ratio = (after - 1)->_factor / (adjustment == 1 ? factors.back()._factor : 1.);
	bar.open *= ratio;
	bar.high *= ratio;
	bar.low *= ratio;
	bar.close *= ratio;
	return std::isfinite(bar.high) && bar.low > 0;
}

WTSKlineSlice* WtDataReader::readRange(const char* stdCode, WTSKlinePeriod period, uint32_t count, uint64_t etime)
{
	auto info = CodeHelper::extractStdCode(stdCode, _hot_mgr);
	auto commodity = _base_data_mgr->getCommodity(info._exchg, info._product);
	if (!count || !commodity)
		return nullptr;
	uint32_t date, time;
	TimeUtils::getDateTime(date, time);
	const uint64_t now = uint64_t(date) * 10000 + time / 100000;
	if (_active_trading_date)
		date = _active_trading_date;
	if (!etime)
		etime = uint64_t(_sink->get_date()) * 10000 + _sink->get_min_time();
	const bool daily = period == KP_DAY;
	const char* name = daily ? "d1" : (period == KP_Minute1 ? "m1" : "m5");
	auto window = plan(_base_data_mgr, commodity, daily ? 0 : (period == KP_Minute1 ? 1 : 5),
		count, std::min(etime, now), now);
	if (window.labels.size() != count)
	{
		_sink->reader_log(LL_WARN, fmt::format("{} {} cannot plan {} closed bars", stdCode, name, count).c_str());
		return nullptr;
	}
	std::string raw = stdCode;
	if (info.isExright())
		raw.pop_back();
	if (_active_trading_date)
	{
		// 即使预热暂未读到数据，换日后也保留对这个基础周期的通知。
		auto& list = _bars_cache[std::string(stdCode) + "#" + name];
		list._code = stdCode;
		list._exchg = info._exchg;
		list._period = period;
		list._raw_code = info._code;
		list._range = true;
	}
	auto& cache = _windows[raw + "#" + name];
	// 先在本次请求内合并原价。不同失败轮次的零散响应不可拼成一份完整快照。
	const bool preload = !cache.first || window.labels.front() < cache.first;
	std::map<uint64_t, WTSBarStruct> pending;
	std::vector<WTSBarStruct> archive, result;
	bool readToday = false, readHistory = false;
	auto archiveRow = [&](uint64_t stamp) -> const WTSBarStruct* {
		if (!readHistory)
		{
			readHistory = true;
			auto dir = daily ? "day/" : (period == KP_Minute1 ? "min1/" : "min5/");
			readArchive(_his_dir + dir + info._exchg + "/" + info._code + ".dsb", period, archive);
		}
		auto it = std::lower_bound(archive.begin(), archive.end(), stamp,
			[daily](const WTSBarStruct& b, uint64_t t) { return label(b, daily) < t; });
		return it != archive.end() && label(*it, daily) == stamp && valid(*it, daily) ? &*it : nullptr;
	};

	if (preload && _has_rolled)
	{
		// 换日以后优先使用已归档的历史行。Loader 补归档不足的标签及当日窗口。
		for (auto stamp : window.labels)
			if (stamp / 10000 < date)
				if (auto bar = archiveRow(stamp))
					pending.emplace(stamp, *bar);
	}
	if (preload && pending.size() < window.labels.size())
	{
		std::vector<WTSBarStruct> rows;
		if (_loader->loadBarsByRange(&rows, raw.c_str(), period, window.first, window.last,
			[](void* obj, WTSBarStruct* bars, uint32_t n) {
				if (bars && n)
				{
					auto& out = *static_cast<std::vector<WTSBarStruct>*>(obj);
					out.insert(out.end(), bars, bars + n);
				}
			}))
		{
			for (auto& bar : rows)
			{
				auto stamp = label(bar, daily);
				if (stamp < window.first || stamp > window.last || !valid(bar, daily))
					continue;
				auto archived = _has_rolled && stamp / 10000 < date ? archiveRow(stamp) : nullptr;
				pending.emplace(stamp, archived ? *archived : bar);
			}
		}
	}
	auto& prices = preload ? pending : cache.prices;
	for (auto stamp : window.labels)
	{
		if (!prices.count(stamp) && !daily && stamp / 10000 == date && !readToday)
		{
			readToday = true;
			auto pair = getRTKilneBlock(info._exchg, info._code, period);
			if (pair)
			{
				auto n = realtimeSize(pair->_block, pair->_file->size(), period);
				for (uint32_t i = 0; i < n; ++i)
				{
					auto bar = pair->_block->_bars[i];
					auto key = label(bar, false);
					if (bar.date == date && key <= window.labels.back() && valid(bar, false))
						prices.emplace(key, bar);
				}
			}
		}
		if (!prices.count(stamp) && stamp / 10000 < date)
			if (auto bar = archiveRow(stamp))
				prices.emplace(stamp, *bar);
		auto found = prices.find(stamp);
		if (found == prices.end())
		{
			// WtPorter 强制缓存。不能让后续新线凑满根数而永久绕过缺口。
			_sink->reader_log(LL_WARN, fmt::format("{} {} first missing bar {}", stdCode, name, stamp).c_str());
			return nullptr;
		}
		result.push_back(found->second);
	}
	// 所有目标标签齐全后才一次性调整，原价、前复权、后复权共享同一份输入。
	if (info.isExright())
	{
		for (auto& bar : result)
			if (!adjustRangeBar(bar, raw, info._exright))
			{
				_sink->reader_log(LL_ERROR, fmt::format("{} invalid or missing adjustment factors", raw).c_str());
				return nullptr;
			}
	}
	if (preload)
	{
		cache.prices.swap(pending);
		cache.first = window.labels.front();
	}
	auto& list = _bars_cache[std::string(stdCode) + "#" + name];
	list._code = stdCode;
	list._exchg = info._exchg;
	list._period = period;
	list._bars.swap(result);
	list._raw_code = info._code;
	list._range = true;
	// 次日预热/查询只读取数据，不替代当天 on_bar。新会话的通知游标由 notifyRange 推进。
	if (!_has_rolled)
		list._range_through = std::max(list._range_through, window.labels.back());
	return WTSKlineSlice::create(stdCode, period, 1, list._bars.data(), (int32_t)list._bars.size());
}

void WtDataReader::notifyRange(BarsList& list, RTKlineBlockPair& pair, uint64_t now)
{
	list._notifications.clear();
	auto info = CodeHelper::extractStdCode(list._code.c_str(), _hot_mgr);
	auto raw = list._code.substr(0, list._code.size() - (info.isExright() ? 1 : 0));
	auto& prices = _windows[raw + (list._period == KP_Minute1 ? "#m1" : "#m5")].prices;
	auto n = realtimeSize(pair._block, pair._file->size(), list._period);
	for (uint32_t i = 0; i < n; ++i)
	{
		auto bar = pair._block->_bars[i];
		auto stamp = label(bar, false);
		if (stamp <= list._range_through || stamp > now || stamp / 10000 != now / 10000)
			continue;
		auto it = prices.find(stamp);
		if (it != prices.end())
			bar = it->second;
		if (!valid(bar, false))
			continue;
		auto original = bar;
		if (!adjustRangeBar(bar, raw, info._exright))
			continue;
		if (_active_trading_date)
			prices.emplace(stamp, original);
		list._range_through = stamp;
		list._notifications.push_back(bar);
		_sink->on_bar(list._code.c_str(), list._period, &list._notifications.back());
	}
}
