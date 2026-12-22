#pragma once

#include "AdapterTypes.h"
#include "../../Includes/WTSDataDef.hpp"
#include "../../Includes/WTSTradeDef.hpp"

namespace guanheng::qmt
{
// WT can retain quotes and reports beyond the lifetime of the plugin worker.
template<class T> class RetainedValue : public T
{
public:
    void release() override { wtp::WTSObject::release(); }
};

// 异步拒单回调可能晚于调用方的线程退出，不能持有该线程池中的委托。
inline WtRef<wtp::WTSEntrust> copyEntrust(const wtp::WTSEntrust& order)
{
    WtRef<wtp::WTSEntrust> row(new RetainedValue<wtp::WTSEntrust>());
    row->setCode(order.getCode());
    row->setExchange(order.getExchg());
    row->setVolume(order.getVolume());
    row->setPrice(order.getPrice());
    row->setBusinessType(order.getBusinessType());
    row->setContractInfo(order.getContractInfo());
    row->setEntrustID(order.getEntrustID());
    row->setUserTag(order.getUserTag());
    row->setDirection(order.getDirection());
    row->setOffsetType(order.getOffsetType());
    row->setPriceType(order.getPriceType());
    row->setOrderFlag(order.getOrderFlag());
    if (order.isNet()) row->setNetDirection(order.isBuy());
    return row;
}
}
