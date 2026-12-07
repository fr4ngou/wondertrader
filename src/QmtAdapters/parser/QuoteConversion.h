#pragma once

#include "../common/GrpcValues.h"
#include "../../Includes/WTSStruct.h"
#include "qmt/proxy/v1/common.pb.h"

namespace guanheng::qmt
{
// 实时推送和历史快照共用同一口径。SDK 的成交量与盘口量已经是股/份。
inline wtp::WTSTickStruct toWtTick(const ::qmt::proxy::v1::Tick& source)
{
    const auto& symbol = source.instrument().stock_code();
    const auto exchange = wtExchange(symbol);
    auto stamp = shanghaiTime(source.time_ms());
    requireSource(source.trading_day() == stamp.date, "source trading day differs from mainland tick date");
    for (auto value : {source.last(), source.open(), source.high(), source.low(), source.previous_close(), source.amount()})
        requireSource(std::isfinite(value) && value >= 0, "invalid source quote value");
    wtp::WTSTickStruct out;
    std::copy_n(symbol.data(), 6, out.code);
    std::copy(exchange.begin(), exchange.end(), out.exchg);
    out.trading_date = source.trading_day();
    out.action_date = stamp.date;
    out.action_time = stamp.time;
    out.price = source.last();
    out.open = source.open();
    out.high = source.high();
    out.low = source.low();
    out.pre_close = source.previous_close();
    out.total_volume = wtQuantity(source.volume());
    out.total_turnover = source.amount();
    auto copySide = [](const auto& levels, double (&prices)[10], double (&volumes)[10], bool bids) {
        auto count = std::min<int>(10, levels.size());
        for (int i = 0; i < count; ++i)
        {
            auto price = levels[i].price();
            requireSource(std::isfinite(price) && price > 0 && (i == 0 ||
                (bids ? prices[i-1] > price : prices[i-1] < price)), "invalid source book depth");
            prices[i] = price;
            volumes[i] = wtQuantity(levels[i].quantity());
        }
    };
    copySide(source.bids().levels(), out.bid_prices, out.bid_qty, true);
    copySide(source.asks().levels(), out.ask_prices, out.ask_qty, false);
    return out;
}
}
