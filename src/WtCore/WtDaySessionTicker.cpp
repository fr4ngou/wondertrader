#include "WtDaySessionTicker.h"
#include "WtEngine.h"
#include <algorithm>
#include <functional>
#include <stdexcept>

#include "../Share/TimeUtils.hpp"
#include "../Includes/IDataReader.h"
#include "../Includes/WTSSessionInfo.hpp"
#include "../Includes/WTSDataDef.hpp"
#include "../Includes/IBaseDataMgr.h"
#include "../Includes/WTSContractInfo.hpp"

#include "../WTSTools/WTSLogger.h"

USING_NS_WTP;

namespace
{
	thread_local const WtDaySessionTicker* currentTicker = nullptr;

	class DispatchScope
	{
	public:
		explicit DispatchScope(const WtDaySessionTicker* ticker) : _previous(currentTicker)
		{
			currentTicker = ticker;
		}
		~DispatchScope() { currentTicker = _previous; }

	private:
		const WtDaySessionTicker* _previous;
	};
}

bool WtDaySessionTicker::is_dispatching(const WtEngine* engine)
{
	return currentTicker && currentTicker->_engine == engine;
}

void WtDaySessionTicker::init(IDataReader* store, const char* sessionID)
{
	_store = store;
	_s_info = _engine->get_session_info(sessionID);
	if(_s_info == NULL)
		WTSLogger::fatal("Session {} is invalid, DaySessionTicker cannot run correctly", sessionID);
	else
		WTSLogger::info("DaySessionTicker will drive engine with session {}", sessionID);

	TimeUtils::getDateTime(_date, _time);
	if (_s_info)
	{
		for (uint32_t i = 1; i <= _s_info->getTradingMins(); ++i)
			_closes.push_back(_s_info->minuteToTime(i));

		// Rollover mode uses day sessions on the same calendar date.
		if (_s_info->getOffsetMins() != 0 || _closes.empty() || _closes.back() > 2359
			|| std::adjacent_find(_closes.begin(), _closes.end(), std::greater_equal<uint32_t>()) != _closes.end())
			throw std::invalid_argument("Trading day rollover requires a daytime session");
	}
}

void WtDaySessionTicker::trigger_price(WTSTickData* curTick)
{
	if (_engine )
	{
		WTSContractInfo* cInfo = curTick->getContractInfo();
		std::string stdCode = curTick->code();
		_engine->on_tick(stdCode.c_str(), curTick);

		if (!cInfo->isFlat())
		{
			WTSTickData* hotTick = WTSTickData::create(curTick->getTickStruct());
			const char* hotCode = cInfo->getHotCode();
			hotTick->setCode(hotCode);
			_engine->on_tick(hotCode, hotTick);
			hotTick->release();
		}
	}
}

void WtDaySessionTicker::emitClosedMinute(uint32_t last, bool schedule)
{
	if (last <= _last_emit_pos)
		return;
	uint32_t minute = _closes[last - 1];
	_last_emit_pos = last;
	_engine->set_date_time(_session_day, minute, 0, minute);
	// The Reader delivers all newly visible bars in order. A delayed clock wakes the
	// real-time strategy at the latest boundary instead of replaying past schedules.
	if (_store)
		_engine->on_minute_end_rollover(_session_day, minute, last == _closes.size() ? _session_day : 0);
	if (schedule)
		_engine->on_schedule(_session_day, minute);
}

void WtDaySessionTicker::finishTradingDay(bool publishClose)
{
	if (!_session_open)
		return;
	_in_trading = false;
	if (publishClose)
	{
		_engine->prepare_closing_minute();
		emitClosedMinute(uint32_t(_closes.size()));
	}
	_engine->finish_trading_day(_session_day);
	_session_open = false;
}

void WtDaySessionTicker::advanceTradingClock(uint32_t date, uint32_t stamp)
{
	uint32_t minute = stamp / 100000;
	if (date < _session_day || (date == _session_day && (!_session_open || stamp < _clock_stamp)))
		return;
	const bool newDay = date > _session_day;
	if (newDay)
	{
		if (_session_open)
			WTSLogger::warn("Trading day {} closed after a date change; skipped stale schedules", _session_day);
		finishTradingDay(false);
		if (minute < _s_info->getOpenTime() || minute >= _s_info->getCloseTime()
			|| _engine->get_basedata_mgr()->isHoliday("CHINA", date, true))
			return;

		_session_day = date;
		_session_open = true;
		_latest_tick.clear();
		_date = date;
		_time = minute * 100000;
		// Initial late startup treats earlier bars as history. A running strategy still
		// needs the next day's first closed bar if its first clock update arrives late.
		_last_emit_pos = _opened_once ? 0 :
			uint32_t(std::upper_bound(_closes.begin(), _closes.end(), minute) - _closes.begin());
	}
	_clock_stamp = stamp;
	_in_trading = _s_info->isInTradingTime(minute, true);
	if (newDay)
	{
		{
			auto guard = _engine->lock_data();
			_engine->set_trading_day_clock(date, date, minute, 0, minute);
			_engine->prepare_trading_day(date);
		}
		_engine->on_session_begin();
		_opened_once = true;
	}
	if (minute >= _s_info->getCloseTime())
	{
		uint32_t close = _s_info->getCloseTime();
		emitClosedMinute(uint32_t(_closes.size() - 1), false);
		// The Writer runs in another process. Allow its final row to arrive after the
		// exchange minute, but do not wait indefinitely for suspended or missing symbols.
		if (stamp >= close * 100000 + 1000 && (!_store || _engine->has_trading_day_close_bars(date, close)))
			finishTradingDay(true);
		else if (stamp >= close * 100000 + 5000)
		{
			WTSLogger::warn("Trading day {} ended with missing closing DMB bars", date);
			finishTradingDay(true);
		}
	}
	else
		emitClosedMinute(uint32_t(std::upper_bound(_closes.begin(), _closes.end(), minute) - _closes.begin()));
}

void WtDaySessionTicker::on_tick(WTSTickData* curTick)
{
	StdUniqueLock lock(_mtx);
	DispatchScope dispatch(this);
	uint32_t date = curTick->actiondate();
	uint32_t stamp = curTick->actiontime();
	uint32_t minute = stamp / 100000;
	if (!_started || date != curTick->tradingdate() || date < _session_day)
		return;

	if (date == _session_day)
	{
		auto latest = _latest_tick.find(curTick->code());
		if (latest != _latest_tick.end() && stamp < latest->second)
			return;
	}
	auto deliver = [&] {
		_latest_tick[curTick->code()] = stamp;
		trigger_price(curTick);
	};

	const bool lastOfSection = _s_info->isLastOfSection(minute);
	const bool inTrading = _s_info->isInTradingTime(minute, true);
	const auto emitted = _last_emit_pos.load();
	if (_session_open && date == _session_day
		&& (stamp < _time || (emitted && minute < _closes[emitted - 1])))
	{
		// Exchange timestamps are not globally ordered across instruments.
		if (inTrading || lastOfSection)
			deliver();
		return;
	}

	// The closing auction Tick may be timestamped at the end of the last section.
	if (_session_open && date == _session_day && lastOfSection)
	{
		_date = date;
		_time = stamp;
		_engine->set_date_time(date, minute, stamp % 100000, minute);
		deliver();
		advanceTradingClock(date, stamp);
		return;
	}
	advanceTradingClock(date, stamp);
	if (_session_open && date == _session_day && inTrading)
	{
		_date = date;
		_time = stamp;
		_engine->set_date_time(date, minute, stamp % 100000, minute);
		deliver();
	}
}

void WtDaySessionTicker::run()
{
	if (_thrd)
		return;

	/*
	 *	By Wesley @ 2022.12.06
	 *	这里一定要在初始化之前把交易日确定下来
	 *	不然如果策略在on_init的时候调用一些依赖交易日的接口就会出错
	 */
	uint32_t curTDate = _engine->get_basedata_mgr()->calcTradingDate(_s_info->id(), _engine->get_date(), _engine->get_min_time(), true);
	_engine->set_trading_date(curTDate);
	WTSLogger::info("Trading date confirmed: {}", curTDate);

	uint32_t minute = _time / 100000;
	_engine->set_date_time(_date, minute, _time % 100000, minute);
	if (minute >= _s_info->getCloseTime() || _engine->get_basedata_mgr()->isHoliday("CHINA", _date, true))
	{
		_session_day = _date;
		if (_store)
			_engine->init_trading_day(_date, true);
	}
	else if (_store)
		_engine->init_trading_day(_date, false);
	_engine->on_init();

	{
		StdUniqueLock lock(_mtx);
		DispatchScope dispatch(this);
		_started = true;
		advanceTradingClock(_date, _time);
	}
	_thrd.reset(new StdThread([this]() {
		while (!_stopped)
		{
			{
				StdUniqueLock lock(_mtx);
				DispatchScope dispatch(this);
				uint32_t date, stamp;
				TimeUtils::getDateTime(date, stamp);
				advanceTradingClock(date, stamp);
			}
			std::this_thread::sleep_for(std::chrono::milliseconds(100));
		}
	}));
}

void WtDaySessionTicker::stop()
{
	_stopped = true;
	if (_thrd)
	{
		_thrd->join();
		_thrd.reset();
	}
}

uint32_t WtDaySessionTicker::time_to_mins(uint32_t uTime) const
{
	if (_s_info == NULL)
		return uTime;

	return _s_info->timeToMinutes(uTime, true);
}
