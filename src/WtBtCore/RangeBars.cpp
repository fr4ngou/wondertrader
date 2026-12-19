#include "HisDataReplayer.h"
#include "../Includes/WTSContractInfo.hpp"
#include "../Includes/WTSDataDef.hpp"
#include "../Share/BarHistory.hpp"
#include "../Share/CodeHelper.hpp"
#include "../WTSTools/WTSDataFactory.h"
#include "../WTSTools/WTSLogger.h"
#include <algorithm>

namespace
{
	using BarHistory::label;
	using BarHistory::valid;
	using BarHistory::FirstDate;

	struct CloseGroup
	{
		uint32_t first, close;
	};

	// 用 WT 的交易分钟和小节对齐规则找合成线的首个原始标签。
	std::vector<CloseGroup> closeGroups(WTSSessionInfo* session, const std::vector<uint32_t>& slots,
		uint32_t step, uint32_t width, bool align)
	{
		std::vector<CloseGroup> groups;
		const auto sections = session->getSecMinList();
		for (auto slot : slots)
		{
			uint32_t minute = session->timeToMinutes(slot);
			uint32_t offset = 0;
			uint32_t ceiling = session->getTradingMins();
			if (align)
			{
				auto section = std::lower_bound(sections.begin(), sections.end(), minute);
				if (section == sections.end())
					continue;
				ceiling = *section;
				if (section != sections.begin())
					offset = *(section - 1);
			}
			if (minute <= offset)
				continue;
			// WTSDataFactory 在首个小节减一个基础周期，后续小节按原生偏移量分组。
		uint32_t index = minute - (offset ? offset : step);
		uint64_t finish = uint64_t(offset) + (uint64_t(index) / width + 1) * width;
			if (align)
				finish = std::min<uint64_t>(finish, ceiling);
			if (finish > ceiling)
				break;
			auto close = session->minuteToTime(uint32_t(finish));
			if (groups.empty() || groups.back().close != close)
				groups.push_back({slot, close});
		}
		return groups;
	}

	struct Received
	{
		std::vector<WTSBarStruct> bars;
		std::set<uint32_t> suspended;
	};
}

bool HisDataReplayer::usesRangeBars(const char* code, WTSKlinePeriod period, uint32_t times) const
{
	return _bt_loader && _bt_loader->supportsBarsByRange()
		&& (strncmp(code, "SSE.", 4) == 0 || strncmp(code, "SZSE.", 5) == 0)
		&& (period != KP_DAY || times == 1);
}

std::string HisDataReplayer::rangeHistoryError() const
{
	std::lock_guard<std::mutex> lock(_range_error_mutex);
	return _range_error;
}

bool HisDataReplayer::failRangeHistory(std::string error)
{
	{
		std::lock_guard<std::mutex> lock(_range_error_mutex);
		if (_range_error.empty())
			_range_error = error;
	}
	WTSLogger::error("{}", error);
	_terminated = true;
	return false;
}

void HisDataReplayer::resetRangeHistory()
{
	{
		std::lock_guard<std::mutex> lock(_range_error_mutex);
		_range_error.clear();
	}
	if (_bt_loader && _bt_loader->supportsBarsByRange())
	{
		_range_prices.clear();
		_bars_cache.clear();
		_codes_in_subbed.clear();
		_codes_in_unsubbed.clear();
	}
}

bool HisDataReplayer::prepareRangeBars(const std::string& key, const char* stdCode, WTSKlinePeriod period,
	uint32_t times, uint32_t count, bool subscribed)
{
	if (_terminated)
		return false;

	auto code = CodeHelper::extractStdCode(stdCode, &_hot_mgr);
	auto session = get_session_info(stdCode, true);
	if (!session || _cur_date < FirstDate || _end_time / 10000 < _cur_date)
		return failRangeHistory(fmt::format("{} invalid backtest history window", stdCode));

	const bool daily = period == KP_DAY;
	const uint32_t step = daily ? 0 : (period == KP_Minute1 ? 1 : 5);
	const auto slots = BarHistory::sessionCloses(session, step);
	const uint64_t width = uint64_t(step) * times;
	const uint64_t cutoff = uint64_t(_cur_date) * 10000 + _cur_time;
	if (slots.empty() || width > session->getTradingMins() || count > (_cur_date / 10000 - 1989) * 366ULL * slots.size())
		return failRangeHistory(fmt::format("{} cannot plan {} backtest bars", stdCode, count));

	auto& cache = subscribed ? _bars_cache : _unbars_cache;
	auto cached = cache.find(key);
	BarsListPtr previous = cached == cache.end() ? nullptr : cached->second;
	if (previous && previous->_cursor >= count)
		return true;
	uint64_t visible = cutoff - (_range_before_close ? 1 : 0);
	if (previous && previous->_cursor < previous->_bars.size())
	{
		auto next = label(previous->_bars[previous->_cursor], daily) + (daily ? session->getCloseTime() : 0);
		visible = std::min(visible, next - 1);
	}
	auto closedThrough = [daily, visible, session](const WTSBarStruct& bar) {
		return label(bar, daily) + (daily ? session->getCloseTime() : 0) <= visible;
	};

	std::string raw = stdCode;
	if (code.isExright())
		raw.pop_back();
	auto& prices = _range_prices[fmt::format("{}#{}", raw, int(period))];
	const auto groups = times == 1 ? std::vector<CloseGroup>{} :
		closeGroups(session, slots, step, uint32_t(width), _align_by_section);
	const std::string product = code.stdCommID();
	auto trading = [&](uint32_t day) { return !_bd_mgr.isHoliday(product.c_str(), day); };

	// 从回放时钟往前倒推策略请求的完整周期。停牌日经来源确认后才从窗口扣除。
	auto warmupStart = [&]() -> uint64_t {
		if (!count)
			return daily ? uint64_t(_cur_date) * 10000 : cutoff;
		uint32_t remaining = count;
		for (uint32_t day = _cur_date; day >= FirstDate; day = TimeUtils::getNextDate(day, -1))
		{
			if (!trading(day) || prices.suspended.count(day))
				continue;
			uint64_t midnight = uint64_t(day) * 10000;
			if (times == 1)
			{
				for (auto it = slots.rbegin(); it != slots.rend(); ++it)
					if (midnight + *it <= visible && !--remaining)
						return midnight + (daily ? 0 : *it);
			}
			else
			{
				for (auto it = groups.rbegin(); it != groups.rend(); ++it)
					if (midnight + it->close <= visible && !--remaining)
						return midnight + it->first;
			}
		}
		return 0;
	};

	// 扩窗时只核对快照起点之前的标签，已核验的数据继续复用。
	auto load = [&](uint64_t first) -> bool {
		std::vector<uint64_t> expected;
		for (uint32_t day = uint32_t(first / 10000); day <= _end_time / 10000; day = TimeUtils::getNextDate(day))
		{
			if (!trading(day) || prices.suspended.count(day))
				continue;
			uint64_t midnight = uint64_t(day) * 10000;
			for (auto slot : slots)
			{
				uint64_t stamp = midnight + (daily ? 0 : slot);
				if (prices.first && stamp >= prices.first)
					break;
				if (stamp >= first && midnight + slot <= _end_time)
					expected.push_back(stamp);
			}
			if (prices.first && midnight + 2359 >= prices.first)
				break;
		}

		std::map<uint64_t, WTSBarStruct> rows;
		std::set<uint32_t> daysWithBars;
		auto add = [&](const WTSBarStruct& bar) {
			const auto stamp = label(bar, daily);
			if (!valid(bar, daily))
				return;
			daysWithBars.insert(bar.date);
			if (std::binary_search(expected.begin(), expected.end(), stamp))
				rows.emplace(stamp, bar);
		};
		if (_mode == "csv")
		{
			BarsList local;
			if (readBarsFromCSV(raw.c_str(), period, local, false))
				for (const auto& bar : local._bars)
					add(bar);
		}
		else
		{
			_his_dt_mgr.load_raw_bars(code._exchg, code._code, period, [&](std::string& data) {
				if (data.size() % sizeof(WTSBarStruct))
					return;
				for (size_t offset = 0; offset < data.size(); offset += sizeof(WTSBarStruct))
				{
					WTSBarStruct bar;
					memcpy(&bar, data.data() + offset, sizeof(bar));
					add(bar);
				}
			});
		}
		for (const auto& bar : prices.rows)
			daysWithBars.insert(bar.date);

		std::set<uint32_t> suspended;
		for (size_t i = 0; i < expected.size();)
		{
			if (rows.count(expected[i]) || (suspended.count(uint32_t(expected[i] / 10000))
				&& !daysWithBars.count(uint32_t(expected[i] / 10000))))
			{
				++i;
				continue;
			}
			size_t end = i + 1;
			while (end < expected.size() && !rows.count(expected[end]))
				++end;
			auto lo = expected[i ? i - 1 : i];
			auto hi = expected[end < expected.size() ? end : end - 1];
			Received received;
			bool loaded = _bt_loader->loadBarsByRange(&received, raw.c_str(), period, lo, hi,
				[](void* obj, WTSBarStruct* bars, uint32_t n) {
					if (bars && n)
					{
						auto& out = static_cast<Received*>(obj)->bars;
						out.insert(out.end(), bars, bars + n);
					}
				}, [](void* obj, const uint32_t* days, uint32_t n) {
					if (days && n)
						static_cast<Received*>(obj)->suspended.insert(days, days + n);
				});
			if (loaded)
			{
				auto localCount = rows.size();
				for (const auto& bar : received.bars)
				{
					auto stamp = label(bar, daily);
					if (lo <= stamp && stamp <= hi)
						add(bar);
				}
				for (auto day : received.suspended)
					if (day >= lo / 10000 && day <= hi / 10000)
						suspended.insert(day);
				WTSLogger::info("{} {} backtest range {} to {} filled {} bars",
					raw, PERIOD_NAME[period], lo, hi, rows.size() - localCount);
			}
			i = end;
		}

		for (auto stamp : expected)
		{
			uint32_t day = uint32_t(stamp / 10000);
			if (!rows.count(stamp) && !(suspended.count(day) && !daysWithBars.count(day)))
				return failRangeHistory(fmt::format("{} {} backtest history gap at {}", stdCode, PERIOD_NAME[period], stamp));
		}
		for (auto day : suspended)
			if (!daysWithBars.count(day))
				prices.suspended.insert(day);
		std::vector<WTSBarStruct> merged;
		merged.reserve(rows.size() + prices.rows.size());
		for (const auto& row : rows)
			merged.push_back(row.second);
		merged.insert(merged.end(), prices.rows.begin(), prices.rows.end());
		prices.rows.swap(merged);
		prices.first = first;
		return true;
	};

	auto first = warmupStart();
	while (first && (!prices.first || first < prices.first))
	{
		if (!load(first))
			return false;
		first = warmupStart();
	}
	if (!first)
		return failRangeHistory(fmt::format("{} insufficient backtest history for {} bars", stdCode, count));

	std::vector<WTSBarStruct> bars;
	auto begin = std::lower_bound(prices.rows.begin(), prices.rows.end(), first,
		[daily](const WTSBarStruct& bar, uint64_t stamp) { return label(bar, daily) < stamp; });
	bars.assign(begin, prices.rows.end());
	if (bars.empty() && count)
		return failRangeHistory(fmt::format("{} no backtest bars in replay window", stdCode));

	double lastFactor = 1;
	if (code.isExright())
	{
		auto& factors = getAdjFactors(code._code, code._exchg, code._product);
		auto factorThrough = [&](uint32_t day) {
			auto it = std::upper_bound(factors.begin(), factors.end(), day,
				[](uint32_t d, const AdjFactor& f) { return d < f._date; });
			return it == factors.begin() ? 1. : (it - 1)->_factor;
		};
		lastFactor = factorThrough(uint32_t(_end_time / 10000));
		double basis = code._exright == 1 ? lastFactor : 1.;
		for (auto& bar : bars)
		{
			double factor = factorThrough(bar.date) / basis;
			if (!std::isfinite(factor) || factor <= 0)
				return failRangeHistory(fmt::format("{} invalid adjustment factor on {}", stdCode, bar.date));
			bar.open *= factor;
			bar.high *= factor;
			bar.low *= factor;
			bar.close *= factor;
			if (_adjust_flag & 1)
				bar.vol /= factor;
			if (_adjust_flag & 2)
				bar.money *= factor;
			if (_adjust_flag & 4)
			{
				bar.hold /= factor;
				bar.add /= factor;
			}
		}
	}

	if (times != 1 && !bars.empty())
	{
		auto rawBars = WTSKlineSlice::create(stdCode, period, 1, bars.data(), bars.size());
		static WTSDataFactory factory;
		auto result = factory.extractKlineData(rawBars, period, times, session, false, _align_by_section);
		rawBars->release();
		if (!result)
			return failRangeHistory(fmt::format("{} cannot resample backtest history", stdCode));
		bars.swap(result->getDataRef());
		result->release();
		if (bars.empty())
			return failRangeHistory(fmt::format("{} no closed resampled backtest bars", stdCode));
	}

	auto entry = previous ? previous : std::make_shared<BarsList>();
	// 运行中的主周期回放持有同一个 BarsList。扩窗只在其左侧追加，并保留下一根的位置。
	if (previous && entry->_cursor != UINT_MAX && !entry->_bars.empty())
	{
		auto oldFirst = label(entry->_bars.front(), daily);
		auto oldStart = std::lower_bound(bars.begin(), bars.end(), oldFirst,
			[daily](const WTSBarStruct& bar, uint64_t stamp) { return label(bar, daily) < stamp; });
		if (oldStart == bars.end() || label(*oldStart, daily) != oldFirst
			|| size_t(bars.end() - oldStart) != entry->_bars.size())
			return failRangeHistory(fmt::format("{} backtest cache expansion changed the replay window", stdCode));
		entry->_cursor += uint32_t(oldStart - bars.begin());
	}
	else
	{
		entry->_cursor = uint32_t(std::partition_point(bars.begin(), bars.end(), closedThrough) - bars.begin());
	}
	entry->_code = stdCode;
	entry->_period = period;
	entry->_times = times;
	entry->_factor = code._exright == 2 ? lastFactor : 1.;
	entry->_bars.swap(bars);
	entry->_count = uint32_t(entry->_bars.size());
	cache[key] = entry;
	return true;
}
