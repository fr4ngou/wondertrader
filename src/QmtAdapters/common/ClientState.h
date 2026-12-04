#pragma once

#include "GrpcValues.h"
#include <boost/uuid/random_generator.hpp>
#include <boost/uuid/uuid_io.hpp>
#include <filesystem>
#include <fstream>
#include <iterator>

namespace guanheng::qmt
{
inline std::string newUuid()
{
    return boost::uuids::to_string(boost::uuids::random_generator()());
}

inline bool canonicalUuid(const std::string& value)
{
    if (value.size() != 36 || value[14] != '4' || std::string("89ab").find(value[19]) == std::string::npos)
        return false;
    for (size_t i = 0; i < value.size(); ++i)
    {
        bool dash = i == 8 || i == 13 || i == 18 || i == 23;
        char c = value[i];
        if (dash ? c != '-' : !(c >= '0' && c <= '9') && !(c >= 'a' && c <= 'f'))
            return false;
    }
    return true;
}

inline std::string readState(const std::filesystem::path& path)
{
    std::ifstream stream(path, std::ios::binary);
    if (!stream.is_open())
        throw std::runtime_error("unable to open private client state");
    std::string data(std::istreambuf_iterator<char>(stream), {});
    if (stream.bad())
        throw std::runtime_error("unable to read private client state");
    return data;
}

// 同目录独立临时文件与原子硬链接保证并发启动时只有一位发布者，原文件永不被替换。
inline std::string initializeState(const std::filesystem::path& path, const std::string& data)
{
    requireSource(path.is_absolute() && std::filesystem::is_directory(path.parent_path()), "private state directory required");
    if (std::filesystem::exists(path))
        return readState(path);
    auto temp = path.parent_path() / newUuid();
    try
    {
        std::ofstream out;
        out.exceptions(std::ios::badbit | std::ios::failbit);
        out.open(temp, std::ios::binary | std::ios::trunc);
        out.write(data.data(), static_cast<std::streamsize>(data.size()));
        out.close();
        std::error_code ec;
        std::filesystem::create_hard_link(temp, path, ec);
        if (ec && !std::filesystem::exists(path))
            throw std::system_error(ec, "create immutable private client state");
        std::filesystem::remove(temp);
        return readState(path);
    }
    catch (...)
    {
        std::error_code ignored;
        std::filesystem::remove(temp, ignored);
        throw;
    }
}

inline std::string loadClientId(const std::filesystem::path& path)
{
    auto value = initializeState(path, newUuid());
    requireSource(canonicalUuid(value), "invalid persisted client UUID");
    return value;
}
}
