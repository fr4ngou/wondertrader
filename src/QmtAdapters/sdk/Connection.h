#pragma once

#include "Export.h"
#include <chrono>
#include <memory>
#include <string>

namespace grpc { class Channel; }
namespace wtp { class WTSVariant; }

namespace guanheng::qmt
{
struct ConnectionConfig
{
    std::string endpoint;               // 带端口的服务端地址，证书须包含该主机名。
    std::string ca_file;                // 信任的服务端签发 CA，绝对路径。
    std::string cert_file;              // 已在 Proxy 登记的客户端证书链，绝对路径。
    std::string key_file;               // 与客户端证书匹配的私钥，绝对路径。
    std::chrono::milliseconds timeout;  // 启动握手或一次完整查询的时间预算。

    std::chrono::milliseconds stream_idle_timeout{15000};  // Watch RPC 从上一帧起允许等待的时间。

    static ConnectionConfig fromVariant(wtp::WTSVariant* cfg);
};

// mTLS 始终验证服务端名称。初次握手须在配置预算内完成。
QMT_SDK_API std::shared_ptr<grpc::Channel> openChannel(const ConnectionConfig& config);
// 可选跳过启动阻塞等待，供异步重连的客户端使用；保留单参导出符号。
QMT_SDK_API std::shared_ptr<grpc::Channel> openChannel(const ConnectionConfig& config, bool waitConnected);
}
