#include "Connection.h"
#include <grpcpp/grpcpp.h>

#include <filesystem>
#include <fstream>
#include <iterator>
#include <stdexcept>

namespace guanheng::qmt
{
namespace
{
std::string readPem(const std::string& path)
{
    if (!std::filesystem::u8path(path).is_absolute())
        throw std::invalid_argument("QMT Proxy credentials require absolute paths");
    std::ifstream input(std::filesystem::u8path(path), std::ios::binary);
    std::string bytes{std::istreambuf_iterator<char>(input), {}};
    if (bytes.empty() || input.bad())
        throw std::runtime_error("Cannot read QMT Proxy credential");
    return bytes;
}
}

std::shared_ptr<grpc::Channel> openChannel(const ConnectionConfig& config)
{
    return openChannel(config, true);
}

std::shared_ptr<grpc::Channel> openChannel(const ConnectionConfig& config, bool waitConnected)
{
    if (config.endpoint.empty() || config.timeout.count() <= 0)
        throw std::invalid_argument("QMT Proxy requires endpoint and positive timeout_ms");
    grpc::SslCredentialsOptions tls;
    tls.pem_root_certs = readPem(config.ca_file);
    tls.pem_cert_chain = readPem(config.cert_file);
    tls.pem_private_key = readPem(config.key_file);
    auto channel = grpc::CreateChannel(config.endpoint, grpc::SslCredentials(tls));
    if (waitConnected && !channel->WaitForConnected(std::chrono::system_clock::now() + config.timeout))
        throw std::runtime_error("QMT Proxy mTLS connection timed out");
    return channel;
}
}
