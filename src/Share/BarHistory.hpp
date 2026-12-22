#pragma once
#include "../Includes/WTSStruct.h"
#include "../Includes/WTSSessionInfo.hpp"
#include <algorithm>
#include <cfloat>
#include <cmath>
#include <cstring>
#include <string>
#include <vector>

namespace BarHistory
{
	inline bool isCashEquity(const char* exchange, const char* product)
	{
		return (!std::strcmp(exchange, "SSE") || !std::strcmp(exchange, "SZSE"))
			&& (!std::strcmp(product, "STK") || !std::strcmp(product, "ETF"));
	}

	inline uint64_t label(const WTSBarStruct& bar, bool daily)
	{
		return daily ? uint64_t(bar.date) * 10000 : 199000000000ULL + bar.time;
	}

	inline bool valid(const WTSBarStruct& bar, bool daily)
	{
		return bar.date > 0 && label(bar, daily) / 10000 == bar.date
			&& std::isfinite(bar.high) && bar.high >= bar.open && bar.high >= bar.close
			&& bar.low > 0 && bar.low <= bar.open && bar.low <= bar.close
			&& std::isfinite(bar.vol) && bar.vol >= 0 && std::isfinite(bar.money) && bar.money >= 0;
	}

	inline void appendBars(void* obj, WTSBarStruct* bars, uint32_t count)
	{
		if (bars && count)
		{
			auto& out = *static_cast<std::vector<WTSBarStruct>*>(obj);
			out.insert(out.end(), bars, bars + count);
		}
	}

	inline void appendRaw(void* obj, WTSBarStruct* bars, uint32_t count)
	{
		if (bars && count)
			static_cast<std::string*>(obj)->append(reinterpret_cast<const char*>(bars), sizeof(WTSBarStruct) * count);
	}

	// 历史回调可能多次交付。合并后必须有序，才能按截止时间二分或转存。
	inline bool ordered(const void* data, size_t count, bool daily)
	{
		uint64_t previous = 0;
		for (size_t i = 0; i < count; ++i)
		{
			WTSBarStruct bar;
			std::memcpy(&bar, static_cast<const char*>(data) + i * sizeof(bar), sizeof(bar));
			const auto stamp = label(bar, daily);
			if (i && stamp <= previous)
				return false;
			previous = stamp;
		}
		return true;
	}

	// 解码后的沪深归档按有效行计数。重复或倒序标签会破坏二分定位，整份拒绝。
	inline bool filterArchive(std::string& buffer, bool daily, uint64_t endTime = UINT64_MAX)
	{
		size_t kept = 0;
		uint64_t previous = 0;
		for (size_t i = 0; i < buffer.size(); i += sizeof(WTSBarStruct))
		{
			WTSBarStruct bar;
			std::memcpy(&bar, buffer.data() + i, sizeof(bar));
			if (!valid(bar, daily))
				continue;
			const auto stamp = label(bar, daily);
			if (stamp <= previous)
				return false;
			previous = stamp;
			if (stamp > endTime)
				continue;
			if (kept != i)
				std::memcpy(buffer.data() + kept, &bar, sizeof(bar));
			kept += sizeof(bar);
		}
		buffer.resize(kept);
		return true;
	}

	inline constexpr uint32_t FirstDate = 19900101;

	template<class FactorMap>
	void collectFactors(void* obj, const char* code, uint32_t* dates, double* factors, uint32_t count)
	{
		if (!code || !count || !dates || !factors)
			return;
		auto& list = (*static_cast<FactorMap*>(obj))[code];
		if (list.empty())
			list.push_back({FirstDate, 1.});
		for (uint32_t i = 0; i < count; ++i)
			list.push_back({dates[i], factors[i]});
		std::stable_sort(list.begin(), list.end(), [](const auto& a, const auto& b) {
			return a._date < b._date;
		});
	}

	template<class FactorList>
	double factorAt(const FactorList& factors, uint32_t date)
	{
		auto after = date ? std::upper_bound(factors.begin(), factors.end(), date,
			[](uint32_t day, const auto& item) { return day < item._date; }) : factors.end();
		if (after == factors.begin())
			return 0;
		const auto factor = (after - 1)->_factor;
		return std::isfinite(factor) && factor > 0 && factor != DBL_MAX ? factor : 0;
	}

	inline bool adjustStockBar(WTSBarStruct& bar, double factor, double base, uint32_t flags)
	{
		if (!base)
			return false;
		const double ratio = factor / base;
		if (!std::isfinite(ratio) || ratio <= 0)
			return false;
		bar.open *= ratio;
		bar.high *= ratio;
		bar.low *= ratio;
		bar.close *= ratio;
		if (flags & 1)
			bar.vol /= ratio;
		if (flags & 2)
			bar.money *= ratio;
		if (flags & 4)
		{
			bar.hold /= ratio;
			bar.add /= ratio;
			if (!std::isfinite(bar.hold) || !std::isfinite(bar.add))
				return false;
		}
		return std::isfinite(bar.high) && std::isfinite(bar.open) && std::isfinite(bar.close)
			&& std::isfinite(bar.low) && bar.low > 0 && std::isfinite(bar.vol) && std::isfinite(bar.money);
	}

	inline std::vector<uint32_t> sessionCloses(WTSSessionInfo* session, uint32_t step)
	{
		std::vector<uint32_t> slots;
		if (!step)
			slots.push_back(session->getCloseTime());
		else
		{
			for (auto& section : session->getTradingSections())
			{
				auto minutes = [](uint32_t t) { return t / 100 * 60 + t % 100; };
				for (auto t = minutes(section.first_raw) + step; t <= minutes(section.second_raw); t += step)
					slots.push_back(t / 60 * 100 + t % 60);
			}
		}
		return slots;
	}
}
