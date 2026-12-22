// 打印当前工具链下的结构体大小与关键字段偏移，供封装安装后离线比对。
#include "../../../Includes/WTSStruct.h"
#include <cstddef>
#include <cstdio>

using namespace wtp;

#define SIZE(T) std::printf(#T " sizeof %zu\n", sizeof(T))
#define FIELD(T, F) std::printf(#T " " #F " %zu\n", offsetof(T, F))

int main()
{
    SIZE(WTSBarStruct);
    FIELD(WTSBarStruct, time);
    FIELD(WTSBarStruct, open);
    FIELD(WTSBarStruct, vol);
    FIELD(WTSBarStruct, add);
    SIZE(WTSTickStruct);
    FIELD(WTSTickStruct, price);
    FIELD(WTSTickStruct, trading_date);
    FIELD(WTSTickStruct, action_time);
    FIELD(WTSTickStruct, bid_prices);
    FIELD(WTSTickStruct, ask_qty);
    SIZE(WTSTransStruct);
    FIELD(WTSTransStruct, index);
    FIELD(WTSTransStruct, volume);
    FIELD(WTSTransStruct, bidorder);
    SIZE(WTSOrdDtlStruct);
    FIELD(WTSOrdDtlStruct, index);
    FIELD(WTSOrdDtlStruct, otype);
    SIZE(WTSOrdQueStruct);
    FIELD(WTSOrdQueStruct, price);
    FIELD(WTSOrdQueStruct, volumes);
}
