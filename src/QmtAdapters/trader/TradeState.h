#pragma once

#include "../common/ClientState.h"
#ifdef _WIN32
#include <winsqlite/winsqlite3.h>
#else
#include <sqlite3.h>
#endif
#include <memory>
#include <optional>
#include <vector>

namespace guanheng::qmt
{
// 一个实例的本地命令身份、WT 委托归属和消费游标。券商成交事实仍由 Proxy 核实。
class TradeState
{
public:
    class Statement
    {
    public:
        Statement(sqlite3* db, const char* sql, std::initializer_list<std::string> values)
        {
            sqlite3_stmt* raw = nullptr;
            if (sqlite3_prepare_v2(db, sql, -1, &raw, nullptr) != SQLITE_OK)
                throw std::runtime_error("prepare trading state failed");
            stmt_.reset(raw);
            int i = 0;
            for (const auto& s : values)
                if (sqlite3_bind_blob(raw, ++i, s.data(), static_cast<int>(s.size()), SQLITE_TRANSIENT) != SQLITE_OK)
                    throw std::runtime_error("bind trading state failed");
        }
        bool row()
        {
            int rc = sqlite3_step(stmt_.get());
            if (rc == SQLITE_DONE) return false;
            if (rc != SQLITE_ROW) throw std::runtime_error("trading state operation failed");
            return true;
        }
        std::string field(int n = 0) const
        {
            auto data = static_cast<const char*>(sqlite3_column_blob(stmt_.get(), n));
            return data ? std::string(data, sqlite3_column_bytes(stmt_.get(), n)) : "";
        }
    private:
        std::unique_ptr<sqlite3_stmt, decltype(&sqlite3_finalize)> stmt_{nullptr, sqlite3_finalize}; // 持有 SQL 语句及绑定值。
    };

    TradeState(const std::filesystem::path& path, const std::string& client, const std::string& endpoint,
               const std::string& binding)
    {
        requireSource(path.is_absolute() && std::filesystem::is_directory(path.parent_path()), "private state_db path required");
        sqlite3* raw = nullptr;
        int rc = sqlite3_open_v2(path.u8string().c_str(), &raw, SQLITE_OPEN_READWRITE | SQLITE_OPEN_CREATE, nullptr);
        db_.reset(raw);
        if (rc != SQLITE_OK) throw std::runtime_error("cannot open private trading state");
        exec("PRAGMA synchronous=FULL");
        exec("CREATE TABLE IF NOT EXISTS owner (singleton INTEGER PRIMARY KEY CHECK(singleton=1), client BLOB, endpoint BLOB, binding BLOB)");
        exec("INSERT OR IGNORE INTO owner VALUES(1,?,?,?)", {client,endpoint,binding});
        requireSource(select("SELECT client FROM owner WHERE client=? AND endpoint=? AND binding=?", {client,endpoint,binding}).has_value(),
                      "trading state belongs to another client, endpoint or account binding");
        exec("CREATE TABLE IF NOT EXISTS commands (id BLOB PRIMARY KEY, kind BLOB, business_id BLOB, body BLOB, pending INTEGER NOT NULL, UNIQUE(kind,business_id))");
        exec("CREATE TABLE IF NOT EXISTS command_runs (command BLOB PRIMARY KEY, run BLOB NOT NULL)");
        exec("CREATE INDEX IF NOT EXISTS pending_commands ON commands(id) WHERE pending=1");
        exec("CREATE TABLE IF NOT EXISTS broker_links (day BLOB, symbol BLOB, broker BLOB, command BLOB, PRIMARY KEY(day,symbol,broker))");
        exec("CREATE TABLE IF NOT EXISTS progress (id INTEGER PRIMARY KEY CHECK(id=1), cursor BLOB)");
    }

    std::optional<std::string> select(const char* sql, std::initializer_list<std::string> values = {})
    {
        Statement stmt(db_.get(), sql, values);
        if (stmt.row()) return stmt.field();
        return {};
    }

    void exec(const char* sql, std::initializer_list<std::string> values = {})
    {
        Statement stmt(db_.get(), sql, values);
        while (stmt.row()) {}
    }

    void recordCommand(const std::string& id, const std::string& kind, const std::string& business,
                       const std::string& payload, const std::string& run)
    {
        exec("BEGIN IMMEDIATE");
        try
        {
            exec("INSERT INTO commands VALUES(?,?,?,?,1)", {id,kind,business,payload});
            // 撤单通过原下单命令归属。回放不会修改原运行编号。
            if (kind == "place") exec("INSERT INTO command_runs VALUES(?,?)", {id,run});
            exec("COMMIT");
        }
        catch (...)
        {
            exec("ROLLBACK");
            throw;
        }
    }

    std::vector<std::string> pending()
    {
        Statement q(db_.get(), "SELECT id FROM commands WHERE pending=1", {});
        std::vector<std::string> ids;
        while (q.row()) ids.push_back(q.field());
        return ids;
    }
private:
    std::unique_ptr<sqlite3, decltype(&sqlite3_close)> db_{nullptr,sqlite3_close}; // 仅交易属主访问。
};
}
