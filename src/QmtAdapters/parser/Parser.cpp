#include "Parser.h"

#include "../../Includes/WTSDataDef.hpp"

#include <cassert>
#include <cstring>
#include <string>
#include <string_view>

namespace guanheng::qmt
{
namespace
{
template<std::size_t N>
std::string_view boundedText(const char (&part)[N])
{
    const auto* end = static_cast<const char*>(std::memchr(part, 0, N));
    return end ? std::string_view(part, end - part) : std::string_view{};
}
}

Parser::~Parser()
{
    assert(onOwner());
    if (connected_)
        backend_->disconnect();
}

bool Parser::onOwner() const noexcept { return owner_ == std::this_thread::get_id(); }

bool Parser::bind(QuoteBackend* backend) noexcept
{
    if (!onOwner() || backend_ || !backend)
        return false;
    backend_ = backend;
    return true;
}

bool Parser::init(wtp::WTSVariant*) { return onOwner() && backend_; }

void Parser::registerSpi(wtp::IParserSpi* spi)
{
    if (onOwner())
        spi_ = spi;
}

bool Parser::connect()
{
    if (!onOwner() || !backend_ || !spi_)
        return false;
    if (connected_)
        return true;
    connected_ = backend_->connect();
    spi_->handleEvent(wtp::WPE_Connect, connected_ ? 0 : -1);
    return connected_;
}

bool Parser::disconnect()
{
    if (!onOwner())
        return false;
    if (!connected_)
        return true;
    connected_ = false;
    backend_->disconnect();
    if (spi_)
        spi_->handleEvent(wtp::WPE_Close, 0);
    return true;
}

void Parser::release()
{
    if (!onOwner())
        return;
    spi_ = nullptr;
    subscriptions_.clear();
    disconnect();
}

bool Parser::isConnected() { return onOwner() && connected_; }

void Parser::subscribe(const wtp::CodeSet& codes)
{
    if (onOwner())
        subscriptions_.insert(codes.begin(), codes.end());
}

void Parser::unsubscribe(const wtp::CodeSet& codes)
{
    if (onOwner())
        for (const auto& code : codes)
            subscriptions_.erase(code);
}

ReadStatus Parser::pump()
{
    if (!isConnected() || !spi_)
        return ReadStatus::Disconnected;
    wtp::WTSTickStruct tick;
    const auto status = backend_->next(tick);
    if (status == ReadStatus::Disconnected)
        disconnect();
    if (status != ReadStatus::Data)
        return status;

    const auto exchange = boundedText(tick.exchg);
    const auto code = boundedText(tick.code);
    if (exchange.empty() || code.empty() || !subscriptions_.count(std::string(exchange) + "." + std::string(code)))
        return status;

    // 按原生 Parser 的全量快照语义投递，WT 再从累计量推导增量。
    WtRef<wtp::WTSTickData> data(wtp::WTSTickData::create(tick));
    spi_->handleQuote(data.get(), 1);
    return status;
}

}

#ifdef QMT_WITH_GRPC
namespace guanheng::qmt { wtp::IParserApi* createLiveParser(); }
#endif

extern "C"
{
EXPORT_FLAG wtp::IParserApi* createParser()
{
#ifdef QMT_WITH_GRPC
    try { return guanheng::qmt::createLiveParser(); }
#else
    try { return new guanheng::qmt::Parser(); }
#endif
    catch (...) { return nullptr; }
}

EXPORT_FLAG void deleteParser(wtp::IParserApi*& api)
{
#ifdef QMT_WITH_GRPC
    delete api;
    api = nullptr;
#else
    auto* parser = dynamic_cast<guanheng::qmt::Parser*>(api);
    if (parser && parser->onOwner())
    {
        delete parser;
        api = nullptr;
    }
#endif
}

EXPORT_FLAG bool bindQmtParserBackend(wtp::IParserApi* api, guanheng::qmt::QuoteBackend* backend) noexcept
{
    auto* parser = dynamic_cast<guanheng::qmt::Parser*>(api);
    return parser && parser->bind(backend);
}

EXPORT_FLAG guanheng::qmt::ReadStatus pumpQmtParser(wtp::IParserApi* api)
{
    auto* parser = dynamic_cast<guanheng::qmt::Parser*>(api);
    return parser ? parser->pump() : guanheng::qmt::ReadStatus::Disconnected;
}
}
