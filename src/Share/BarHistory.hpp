#pragma once
#include "../Includes/WTSStruct.h"
#include "../Includes/WTSSessionInfo.hpp"
#include <cmath>
#include <vector>

namespace BarHistory
{
	inline uint64_t label(const WTSBarStruct& bar, bool daily)
	{
		return daily ? uint64_t(bar.date) * 10000 : 199000000000ULL + bar.time;
	}

	inline bool valid(const WTSBarStruct& bar, bool daily)
	{
		return label(bar, daily) / 10000 == bar.date
			&& std::isfinite(bar.high) && bar.high >= bar.open && bar.high >= bar.close
			&& bar.low > 0 && bar.low <= bar.open && bar.low <= bar.close
			&& std::isfinite(bar.vol) && bar.vol >= 0 && std::isfinite(bar.money) && bar.money >= 0;
	}

	inline constexpr uint32_t FirstDate = 19900101;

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
