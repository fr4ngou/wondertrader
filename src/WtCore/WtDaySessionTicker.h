#pragma once

#include <atomic>
#include <cstdint>
#include <string>
#include <unordered_map>
#include <vector>

#include "../Includes/WTSMarcos.h"
#include "../Share/StdUtils.hpp"

NS_WTP_BEGIN
class IDataReader;
class WTSSessionInfo;
class WTSTickData;
class WtEngine;

class WtDaySessionTicker
{
public:
	explicit WtDaySessionTicker(WtEngine* engine) : _engine(engine) {}
	~WtDaySessionTicker() { stop(); }

	void init(IDataReader* store, const char* sessionID);
	void on_tick(WTSTickData* tick);
	void run();
	void stop();

	bool is_in_trading() const { return _in_trading.load(); }
	uint32_t time_to_mins(uint32_t time) const;
	static bool is_dispatching(const WtEngine* engine);

private:
	void trigger_price(WTSTickData* tick);
	void advanceTradingClock(uint32_t date, uint32_t stamp);
	void emitClosedMinute(uint32_t last, bool schedule = true);
	void finishTradingDay(bool publishClose);

	WtEngine* _engine;
	IDataReader* _store = nullptr;
	WTSSessionInfo* _s_info = nullptr;
	uint32_t _date = 0;
	uint32_t _time = 0;

	bool _started = false;
	uint32_t _session_day = 0;
	bool _session_open = false;
	uint32_t _clock_stamp = 0;
	bool _opened_once = false;
	std::vector<uint32_t> _closes;
	std::unordered_map<std::string, uint32_t> _latest_tick;

	StdUniqueMutex _mtx;
	std::atomic<bool> _in_trading{false};
	std::atomic<uint32_t> _last_emit_pos{0};
	std::atomic<bool> _stopped{false};
	StdThreadPtr _thrd;
};
NS_WTP_END
