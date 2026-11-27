#pragma once
#ifndef NOMINMAX
#define NOMINMAX
#endif
#include "QmtHttpEndpoint.h"
#include <rapidjson/document.h>
#include <windows.h>
#include <stdexcept>
#include <vector>

namespace guanheng
{
namespace qmt_mapping
{
// 纯源profile/时间/量额投影；不执行I/O，不授来源资格。非法输入抛invalid_argument。
Status invalid(const char* reason);
bool same_source(const SourceSession& a,const SourceSession& b);
std::string qmt_symbol(const std::string& code);
std::uint64_t to_epoch(SYSTEMTIME time);
SYSTEMTIME from_epoch(std::uint64_t epoch,bool shanghai);
std::uint64_t request_epoch(std::uint64_t minute);
std::string qmt_time(std::uint64_t epoch);
std::uint32_t date_of(const SYSTEMTIME& time);
const rapidjson::Value& member(const rapidjson::Value& object,const char* key);
double number(const rapidjson::Value& object,const char* key);
std::uint64_t epoch_of(const rapidjson::Value& object);
void validate_prices(double open,double high,double low,double close,double volume,double amount);
rapidjson::Document parse(const std::string& text);
Status check_profile(const QmtHttpProfile& profile);
// 只携带本地校验步骤和已经规范化的请求证券，供行情诊断使用。
class SnapshotMappingError : public std::invalid_argument
{
public:
    SnapshotMappingError(const char* field, std::string symbol={})
        : std::invalid_argument("qmt_host_snapshot_invalid"), field(field), symbol(std::move(symbol)) {}
    const char* field; // 固定的本地校验字段。
    std::string symbol; // 请求中的规范化沪深代码，批次级错误为空。
};
// 原股票行的报价校验诊断，数值来自未经单位转换的QMT快照。
struct SnapshotRejection
{
    std::string security; // 规范化的原请求证券，供后续合格报价关联。
    std::string reason; // 固定校验字段和请求证券。
    std::string source_values; // 原时间、价格和量额的JSON投影；缺失或类型错误用固定标记。
};
std::string snapshot_reason(const SnapshotMappingError& error);
// 一次解析并完整校验最多 200 证券；返回顺序与请求 codes 一致。
// omit_unformed仅供持续轮询：开盘前未形成OHLC的完整零成交原值不投递。
// rejected非空时隔离每个坏行并保存诊断；整批证券身份与覆盖仍完整校验。
std::vector<MarketSnapshot> map_ticks(const std::vector<std::string>& codes,const std::string& data_json,
    const QmtHttpProfile& profile,const SourceSession& source,bool omit_unformed=false,std::vector<SnapshotRejection>* rejected=nullptr);
MarketSnapshot map_tick(const std::string& code,const std::string& data_json,
    const QmtHttpProfile& profile,const SourceSession& source);
}
}
