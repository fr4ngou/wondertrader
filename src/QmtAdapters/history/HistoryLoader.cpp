#include "HistoryLoader.h"

#include <cmath>
#include <limits>

namespace guanheng::qmt
{
namespace
{
bool supported(wtp::WTSKlinePeriod period)
{
    return period == wtp::KP_DAY || period == wtp::KP_Minute1 || period == wtp::KP_Minute5;
}
}

HistoryLoader::HistoryLoader(HistoryBackend& backend) noexcept : backend_(backend), owner_(std::this_thread::get_id()) {}

bool HistoryLoader::loadBars(void* object, const char* code, wtp::WTSKlinePeriod period, wtp::FuncReadBars callback, BarKind kind)
{
    if (owner_ != std::this_thread::get_id() || !code || !*code || !callback || !supported(period))
        return false;
    auto bars = backend_.bars(code, period, kind);
    if (bars.empty() || bars.size() > std::numeric_limits<std::uint32_t>::max())
        return false;

    std::uint64_t previous = 0;
    for (const auto& bar : bars)
    {
        const auto time = period == wtp::KP_DAY ? bar.date : bar.time;
        if (!bar.date || time <= previous)
            return false;
        previous = time;
    }
    callback(object, bars.data(), static_cast<std::uint32_t>(bars.size()));
    return true;
}

bool HistoryLoader::loadFinalHisBars(void* object, const char* code, wtp::WTSKlinePeriod period, wtp::FuncReadBars callback)
{
    return loadBars(object, code, period, callback, BarKind::Final);
}

bool HistoryLoader::loadRawHisBars(void* object, const char* code, wtp::WTSKlinePeriod period, wtp::FuncReadBars callback)
{
    return loadBars(object, code, period, callback, BarKind::Raw);
}

bool HistoryLoader::loadFactors(void* object, const char* code, wtp::FuncReadFactors callback)
{
    if (owner_ != std::this_thread::get_id() || !code || !callback)
        return false;
    auto series = backend_.factors(code);
    if (series.empty())
        return false;
    for (const auto& item : series)
    {
        if (item.code.empty() || (*code && item.code != code) || item.dates.empty()
            || item.dates.size() != item.factors.size() || item.dates.size() > std::numeric_limits<std::uint32_t>::max())
            return false;
        std::uint32_t previous = 0;
        for (std::size_t i = 0; i < item.dates.size(); ++i)
        {
            if (item.dates[i] <= previous || !std::isfinite(item.factors[i]) || item.factors[i] <= 0)
                return false;
            previous = item.dates[i];
        }
    }
    for (auto& item : series)
        callback(object, item.code.c_str(), item.dates.data(), item.factors.data(), static_cast<std::uint32_t>(item.dates.size()));
    return true;
}

bool HistoryLoader::loadAllAdjFactors(void* object, wtp::FuncReadFactors callback)
{
    return loadFactors(object, "", callback);
}

bool HistoryLoader::loadAdjFactors(void* object, const char* code, wtp::FuncReadFactors callback)
{
    return code && *code && loadFactors(object, code, callback);
}

}
