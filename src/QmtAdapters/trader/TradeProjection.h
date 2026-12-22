#pragma once

#include "../common/AdapterTypes.h"
#include "../../Includes/ITraderApi.h"
#include "../../Includes/WTSTradeDef.hpp"
#include "../../Includes/WTSCollection.hpp"
#include "../common/GrpcValues.h"
#include "../common/RetainedValue.h"
#include "../../Includes/IBaseDataMgr.h"
#include "qmt/proxy/v1/accounts.pb.h"
#include <iomanip>
#include <locale>
#include <sstream>

namespace guanheng::qmt
{
namespace wire = ::qmt::proxy::v1;

inline double money(const std::string& value)
{
    // 禁止空、NaN、Inf、指数及区域设置小数点进入 WT 原生金额字段。
    requireSource(!value.empty(), "source decimal missing");
    size_t i = value[0] == '-' ? 1 : 0;
    auto digits = [](char c) { return c >= '0' && c <= '9'; };
    requireSource(i < value.size() && digits(value[i]), "source decimal invalid");
    while (i < value.size() && digits(value[i])) ++i;
    if (i < value.size())
    {
        requireSource(value[i++] == '.' && i < value.size(), "source decimal invalid");
        while (i < value.size() && digits(value[i])) ++i;
    }
    requireSource(i == value.size(), "source decimal invalid");
    std::istringstream input(value);
    input.imbue(std::locale::classic());
    double result = 0;
    requireSource(bool(input >> result) && std::isfinite(result), "source decimal out of range");
    return result;
}

inline std::string positivePrice(double value)
{
    requireSource(std::isfinite(value) && value > 0, "cash limit price invalid");
    std::ostringstream text;
    text.imbue(std::locale::classic());
    text << std::fixed << std::setprecision(10) << value;
    std::string result = text.str();
    while (result.back() == '0') result.pop_back();
    if (result.back() == '.') result.pop_back();
    requireSource(money(result) == value, "price different after decimal conversion");
    return result;
}

inline void wtText(const std::string& text, bool required = true)
{
    requireSource((!required || !text.empty()) && text.size() < 64 && text.find('\0') == std::string::npos,
                  "invalid identity for WT 64 byte text field");
}

inline std::string exchangeOf(const wire::Instrument& symbol) { return wtExchange(symbol.stock_code()); }

inline wtp::WTSContractInfo* contract(wtp::ITraderSpi& spi, const wire::Instrument& symbol)
{
    auto exchange = exchangeOf(symbol);
    auto* mgr = spi.getBaseDataMgr();
    auto* result = mgr ? mgr->getContract(symbol.stock_code().substr(0,6).c_str(),exchange.c_str()) : nullptr;
    requireSource(result != nullptr, "QMT security is missing from WT contract data");
    return result;
}

inline bool isBuy(wire::Side side)
{
    requireSource(side == wire::SIDE_BUY || side == wire::SIDE_SELL, "unknown cash order side");
    return side == wire::SIDE_BUY;
}

inline wtp::WTSOrderState wtState(wire::OrderStatus status)
{
    switch (status)
    {
    case wire::ORDER_STATUS_PENDING: return wtp::WOS_Submitting;
    case wire::ORDER_STATUS_ACCEPTED: return wtp::WOS_NotTraded_Queuing;
    case wire::ORDER_STATUS_PARTIALLY_FILLED: return wtp::WOS_PartTraded_Queuing;
    case wire::ORDER_STATUS_FILLED: return wtp::WOS_AllTraded;
    case wire::ORDER_STATUS_CANCEL_PENDING: return wtp::WOS_Cancelling;
    case wire::ORDER_STATUS_CANCELED:
    case wire::ORDER_STATUS_REJECTED: return wtp::WOS_Canceled;
    default: throw std::invalid_argument("unmapped source order status");
    }
}

struct OrderOwner
{
    std::string entrust; // WT 本地委托号。
    std::string tag;     // WT 核实的策略执行标签。
};

inline WtRef<wtp::WTSOrderInfo> projectOrder(wtp::ITraderSpi& spi, const wire::OrderUpdate& record, const OrderOwner& owner)
{
    auto* info = contract(spi,record.instrument());
    wtText(record.broker_order_id());
    WtRef<wtp::WTSOrderInfo> row(new RetainedValue<wtp::WTSOrderInfo>());
    row->setCode(record.instrument().stock_code().substr(0,6).c_str());
    row->setExchange(exchangeOf(record.instrument()).c_str());
    row->setContractInfo(info);
    row->setEntrustID(owner.entrust.c_str());
    row->setUserTag(owner.tag.c_str());
    row->setOrderID(record.broker_order_id().c_str());
    row->setDirection(wtp::WDT_LONG);
    row->setNetDirection(isBuy(record.side()));
    row->setOffsetType(isBuy(record.side()) ? wtp::WOT_OPEN : wtp::WOT_CLOSE);
    row->setPriceType(record.has_limit_price() ? wtp::WPT_LIMITPRICE : wtp::WPT_ANYPRICE);
    row->setPrice(record.has_limit_price() ? money(record.limit_price()) : 0);
    requireSource(record.filled_quantity() <= record.ordered_quantity(), "filled above ordered quantity");
    row->setVolume(wtQuantity(record.ordered_quantity()));
    row->setVolTraded(wtQuantity(record.filled_quantity()));
    row->setVolLeft(wtQuantity(record.ordered_quantity()-record.filled_quantity()));
    row->setBusinessType(wtp::BT_CASH);
    row->setOrderFlag(wtp::WOF_NOR);
    row->setOrderType(wtp::WORT_Normal);
    row->setOrderState(wtState(record.status()));
    row->setError(record.status() == wire::ORDER_STATUS_REJECTED);
    row->setStateMsg(record.status_message().c_str());
    if (record.has_created_at_ms())
    {
        row->setOrderDate(shanghaiTime(record.created_at_ms()).date);
        row->setOrderTime(record.created_at_ms());
    }
    return row;
}

// 已回调的 TradeInfo 可被 WT 缓存，在所属线程退出后仍可释放。
class RetainedFill : public RetainedValue<wtp::WTSTradeInfo>
{
public:
    RetainedFill(const std::string& code, const std::string& exchange)
    {
        std::memcpy(m_strCode, code.c_str(), code.size()+1);
        std::memcpy(m_strExchg, exchange.c_str(), exchange.size()+1);
    }
};

inline WtRef<wtp::WTSTradeInfo> projectFill(wtp::ITraderSpi& spi, const wire::Fill& record, const OrderOwner& owner, uint32_t day)
{
    auto* info = contract(spi,record.instrument());
    wtText(record.broker_order_id());
    wtText(record.execution_id());
    WtRef<wtp::WTSTradeInfo> row(new RetainedFill(record.instrument().stock_code().substr(0,6),exchangeOf(record.instrument())));
    row->setContractInfo(info);
    row->setTradeID(record.execution_id().c_str());
    row->setRefOrder(record.broker_order_id().c_str());
    row->setUserTag(owner.tag.c_str());
    row->setDirection(wtp::WDT_LONG);
    row->setNetDirection(isBuy(record.side()));
    row->setOffsetType(isBuy(record.side()) ? wtp::WOT_OPEN : wtp::WOT_CLOSE);
    double price = money(record.price());
    requireSource(record.quantity() && price > 0, "invalid cash execution");
    row->setVolume(wtQuantity(record.quantity()));
    row->setPrice(price);
    row->setAmount(wtQuantity(record.quantity())*price);
    row->setTradeDate(day);
    row->setTradeTime(record.has_executed_at_ms() ? record.executed_at_ms() : 0);
    return row;
}

// 持仓数组可能被 WT 跨线程保留，标的信息与币种随行对象一起发布。
class RetainedPosition : public RetainedValue<wtp::WTSPositionItem>
{
public:
    explicit RetainedPosition(const std::string& symbol)
    {
        auto exchange = wtExchange(symbol);
        std::memcpy(m_strCode, symbol.data(), 6);
        m_strCode[6] = 0;
        std::memcpy(m_strExchg, exchange.c_str(), exchange.size()+1);
        std::memcpy(m_strCurrency, "CNY", 4);
    }
};

inline WtRef<wtp::WTSPositionItem> projectPosition(wtp::ITraderSpi& spi, const wire::Position& record)
{
    auto* info = contract(spi,record.instrument());
    requireSource(record.has_sellable_quantity() && record.sellable_quantity() <= record.quantity(),
                  "source lacks consistent current and sellable holdings");
    auto symbol = record.instrument().stock_code();
    WtRef<wtp::WTSPositionItem> row(new RetainedPosition(symbol));
    row->setContractInfo(info);
    // 与既有现金账户映射一致。WT 的昨仓槽仅承载当前总仓和可卖量；
    // QMT 的昨夜拥股是上一日快照，盘中卖出后不能用它拆分剩余今昨仓。
    row->setDirection(wtp::WDT_LONG);
    row->setPrePosition(wtQuantity(record.quantity()));
    row->setNewPosition(0);
    row->setAvailPrePos(wtQuantity(record.sellable_quantity()));
    row->setAvailNewPos(0);
    return row;
}
}
