#pragma once

#include <algorithm>
#include <chrono>
#include <cmath>
#include <cstdint>
#include <ctime>
#include <stdexcept>
#include <string>

namespace guanheng::qmt
{
inline void requireSource(bool accepted, const char* reason)
{
    if (!accepted)
        throw std::invalid_argument(reason);
}

inline std::string qmtCode(const std::string& exchange, const std::string& code)
{
    requireSource(code.size() == 6 && std::all_of(code.begin(), code.end(),
        [](char c) { return c >= '0' && c <= '9'; }), "invalid mainland security code");
    requireSource(exchange == "SSE" || exchange == "SZSE", "unsupported WT exchange");
    return code + (exchange == "SSE" ? ".SH" : ".SZ");
}

inline std::string wtExchange(const std::string& instrument)
{
    requireSource(instrument.size() == 9, "invalid QMT instrument");
    std::string exchange = instrument.substr(6) == ".SH" ? "SSE" : "SZSE";
    requireSource(qmtCode(exchange, instrument.substr(0, 6)) == instrument, "invalid QMT instrument");
    return exchange;
}

struct ShanghaiTime
{
    unsigned date;  // 上海自然日 YYYYMMDD。
    unsigned time;  // 上海时分秒毫秒 HHMMSSmmm。
};

inline ShanghaiTime shanghaiTime(int64_t utcMs)
{
    requireSource(utcMs > 0 && utcMs < 253402272000000LL, "invalid source UTC timestamp");
    std::time_t seconds = static_cast<std::time_t>(utcMs / 1000 + 8 * 3600);
    std::tm parts{};
#ifdef _WIN32
    requireSource(gmtime_s(&parts, &seconds) == 0, "source time out of range");
#else
    requireSource(gmtime_r(&seconds, &parts) != nullptr, "source time out of range");
#endif
    return {static_cast<unsigned>((parts.tm_year + 1900) * 10000 + (parts.tm_mon + 1) * 100 + parts.tm_mday),
        static_cast<unsigned>((parts.tm_hour * 10000 + parts.tm_min * 100 + parts.tm_sec) * 1000 + utcMs % 1000)};
}

inline double wtQuantity(uint64_t quantity)
{
    requireSource(quantity <= (uint64_t{1} << 53), "quantity exceeds WT exact integer range");
    return static_cast<double>(quantity);
}
}
