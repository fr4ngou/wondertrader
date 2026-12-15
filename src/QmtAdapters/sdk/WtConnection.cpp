#include "Connection.h"
#include "../../Includes/WTSVariant.hpp"
#include <charconv>
#include <algorithm>
#include <stdexcept>

namespace guanheng::qmt
{
ConnectionConfig ConnectionConfig::fromVariant(wtp::WTSVariant* cfg)
{
    if (!cfg || !cfg->isObject())
        throw std::invalid_argument("QMT Proxy configuration is required");
    auto duration = [&](const char* name) {
        auto text = cfg->getString(name);
        unsigned int value = 0;
        auto result = std::from_chars(text.data(), text.data() + text.size(), value);
        if (result.ec != std::errc{} || result.ptr != text.data() + text.size() || !value)
            throw std::invalid_argument(std::string("QMT Proxy requires a positive integer for ") + name);
        return std::chrono::milliseconds(value);
    };
    auto timeout = duration("timeout_ms");
    auto streamIdle = cfg->has("stream_idle_timeout_ms") ? duration("stream_idle_timeout_ms")
        : std::max(timeout, std::chrono::milliseconds(15000)); // 默认 5 秒心跳的三个间隔。
    return {cfg->getString("endpoint"), cfg->getString("ca_file"), cfg->getString("cert_file"),
            cfg->getString("key_file"), timeout, streamIdle};
}
}
