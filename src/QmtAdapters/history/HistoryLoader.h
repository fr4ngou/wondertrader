#pragma once

#include "../../Includes/IDataReader.h"
#include "../../Includes/WTSStruct.h"

#include <cstdint>
#include <string>
#include <string_view>
#include <thread>
#include <vector>

namespace guanheng::qmt
{

enum class BarKind { Raw, Final };

struct FactorSeries
{
    std::string code;                    // WT 标准证券代码。
    std::vector<std::uint32_t> dates;    // 按升序排列的 YYYYMMDD 交易日。
    std::vector<double> factors;         // 与 dates 一一对应的无量纲累计复权因子。
};

class HistoryBackend
{
public:
    virtual ~HistoryBackend() = default;
    // 返回整个已核覆盖的窗口。不可用以空集合表示，条目使用 WT 原生时间和单位。
    virtual std::vector<wtp::WTSBarStruct> bars(std::string_view code, wtp::WTSKlinePeriod period, BarKind kind) = 0;

    // 无证券参数时枚举所有合约，给出合约代码及按日期升序的累计复权因子。
    virtual std::vector<FactorSeries> factors(std::string_view code) = 0;
};

class HistoryLoader final : public wtp::IHisDataLoader
{
public:
    explicit HistoryLoader(HistoryBackend& backend) noexcept;
    bool loadFinalHisBars(void*, const char*, wtp::WTSKlinePeriod, wtp::FuncReadBars) override;
    bool loadRawHisBars(void*, const char*, wtp::WTSKlinePeriod, wtp::FuncReadBars) override;
    bool loadAllAdjFactors(void*, wtp::FuncReadFactors) override;
    bool loadAdjFactors(void*, const char*, wtp::FuncReadFactors) override;

private:
    bool loadBars(void*, const char*, wtp::WTSKlinePeriod, wtp::FuncReadBars, BarKind);
    bool loadFactors(void*, const char*, wtp::FuncReadFactors);
    HistoryBackend& backend_;                     // 由宿主持有，至少存活到加载器析构。
    const std::thread::id owner_;                  // 构造线程负责读取与回填。
};

}
