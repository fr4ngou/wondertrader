/*!
 * \file WtHftTicker.cpp
 * \project	WonderTrader
 *
 * \author Wesley
 * \date 2020/03/30
 * 
 * \brief 
 */
#include "WtHftTicker.h"
#include "WtHftEngine.h"

#include "../Share/TimeUtils.hpp"
#include "../Share/RetainedValue.hpp"
#include "../Includes/WTSSessionInfo.hpp"
#include "../Includes/WTSContractInfo.hpp"
#include "../Includes/IBaseDataMgr.h"
#include "../Includes/IHotMgr.h"
#include "../Share/CodeHelper.hpp"

#include "../WTSTools/WTSLogger.h"

USING_NS_WTP;


WtHftRtTicker::WtHftRtTicker(WtHftEngine* engine)
	: _engine(engine)
	, _stopped(false)
	, _date(0)
	, _time(UINT_MAX)
	, _next_check_time(0)
	, _last_emit_pos(0)
	, _cur_pos(0)
{
}


WtHftRtTicker::~WtHftRtTicker()
{
}

void WtHftRtTicker::init(const char* sessionID)
{
	_s_info = _engine->get_session_info(sessionID);

	TimeUtils::getDateTime(_date, _time);
}

void WtHftRtTicker::trigger_price(WTSTickData* curTick)
{
	if (_engine)
	{
		WTSContractInfo* cInfo = curTick->getContractInfo();
		std::string stdCode = curTick->code();
		_engine->on_tick(stdCode.c_str(), curTick);

		if (!cInfo->isFlat())
		{
			WTSTickData* hotTick = retainedTick(curTick->getTickStruct());
			const char* hotCode = cInfo->getHotCode();
			hotTick->setCode(hotCode);
			_engine->on_tick(hotCode, hotTick);
			hotTick->release();
		}
	}
}

void WtHftRtTicker::on_tick(WTSTickData* curTick)
{
	// 行情和定时器共用分钟游标，同一时刻只能有一方闭合并派发。
	StdUniqueLock lock(_mtx);
	if (_stopped)
		return;

	uint32_t uDate = curTick->actiondate();
	uint32_t uTime = curTick->actiontime();

	if (_date != 0 && (uDate < _date || (uDate == _date && uTime < _time)))
	{
		//WTSLogger::info("行情时间{}小于本地时间{}", uTime, _time);
		trigger_price(curTick);
		return;
	}

	_date = uDate;
	_time = uTime;

	uint32_t curMin = _time / 100000;
	uint32_t curSec = _time % 100000;
	uint32_t minutes = _s_info->timeToMinutes(curMin);
	// 集合竞价也返回 0。传递 Tick，但不能在开盘时就闭合第一根连续交易分钟线。
	if (minutes == INVALID_UINT32 || (minutes == 0 && _s_info->isInAuctionTime(curMin)))
	{
		_engine->set_date_time(_date, curMin, curSec);
		_engine->set_trading_date(curTick->tradingdate());
		trigger_price(curTick);
		return;
	}
	bool isSecEnd = _s_info->isLastOfSection(curMin);
	if (isSecEnd)
	{
		minutes--;
	}
	minutes++;
	uint32_t rawMin = curMin;
	curMin = _s_info->minuteToTime(minutes);

	if (_cur_pos != 0 && _cur_pos < minutes)
	{
		//如果已记录的分钟小于新的分钟, 则需要触发闭合事件
		//这个时候要先触发闭合, 再修改平台时间和价格
		if (_last_emit_pos < _cur_pos)
		{
			//优先修改时间标记
			_last_emit_pos = _cur_pos;

			uint32_t thisMin = _s_info->minuteToTime(_cur_pos);

			WTSLogger::info("Minute Bar {}.{:04d} Closed by data", _date, thisMin);
			_engine->update_minute_bars(_date, thisMin, 0);

			_engine->on_minute_end(_date, thisMin);

			uint32_t offMin = _s_info->offsetTime(thisMin, true);
			if (offMin == _s_info->getCloseTime(true))
			{
				_engine->on_session_end();
			}
		}
	}
	_cur_pos = minutes;
	_engine->set_date_time(_date, curMin, curSec, rawMin);
	_engine->set_trading_date(curTick->tradingdate());
	trigger_price(curTick);

	uint32_t sec = curSec / 1000;
	uint32_t msec = curSec % 1000;
	uint32_t left_ticks = isSecEnd ? 0 : (60 - sec) * 1000 - msec;
	_next_check_time = TimeUtils::getLocalTimeNow() + left_ticks;
}

void WtHftRtTicker::run()
{
	if (_thrd)
		return;

	uint32_t curTDate = _engine->get_basedata_mgr()->calcTradingDate(_s_info->id(), _engine->get_date(), _engine->get_min_time(), true);
	_engine->set_trading_date(curTDate);

	_engine->on_init();

	_engine->on_session_begin();

	_thrd.reset(new StdThread([this](){
		while (!_stopped)
		{
			std::this_thread::sleep_for(std::chrono::milliseconds(10));
			StdUniqueLock lock(_mtx);
			if (_stopped)
				break;
			uint32_t offTime = _s_info->offsetTime(_engine->get_min_time(), true);

			if (_time != UINT_MAX && (_s_info->isInTradingTime(_time / 100000, true) || _last_emit_pos < _cur_pos))
			{
				uint64_t now = TimeUtils::getLocalTimeNow();

				if (now >= _next_check_time && _last_emit_pos < _cur_pos)
				{
					//优先修改时间标记
					_last_emit_pos = _cur_pos;

					uint32_t thisMin = _s_info->minuteToTime(_cur_pos);
					_time = thisMin * 100000;

					//如果thisMin是0, 说明换日了
					//这里是本地计时导致的换日, 说明日期其实还是老日期, 要自动+1
					//同时因为时间是235959xxx, 所以也要手动置为0
					if (thisMin == 0)
					{
						uint32_t lastDate = _date;
						_date = TimeUtils::getNextDate(_date);
						_time = 0;
						WTSLogger::info("Data automatically changed at time 00:00: {} -> {}", lastDate, _date);
					}

					WTSLogger::info("Minute bar {}.{:04d} closed automatically", _date, thisMin);
					_engine->update_minute_bars(_date, thisMin, 0);

					_engine->on_minute_end(_date, thisMin);

					uint32_t offMin = _s_info->offsetTime(thisMin, true);
					if (offMin >= _s_info->getCloseTime(true))
					{
						_engine->on_session_end();
					}

					//145959000
					if (_engine)
						_engine->set_date_time(_date, thisMin, 0);
				}
			}
			else //if(offTime >= _s_info->getOpenTime(true) && offTime <= _s_info->getCloseTime(true))
			{
				//收盘以后，如果发现上次触发的位置不等于总的分钟数，说明少了最后一分钟的闭合逻辑
				uint32_t total_mins = _s_info->getTradingMins();
				if (_time != UINT_MAX && _last_emit_pos != 0 && _last_emit_pos < total_mins && offTime >= _s_info->getCloseTime(true))
				{
					WTSLogger::warn("Tradingday {} will be ended forcely, last_emit_pos: {}, time: {}", _engine->getTradingDate(), _last_emit_pos.fetch_add(0), _time);

					//优先修改时间标记
					_last_emit_pos = total_mins;

					bool bEndingTDate = true;
					uint32_t thisMin = _s_info->getCloseTime(false);
					uint32_t offMin = _s_info->getCloseTime(true);

					WTSLogger::info("Minute bar {}.{:04d} closed automatically", _date, thisMin);
					_engine->update_minute_bars(_date, thisMin, _engine->getTradingDate());

					_engine->on_session_end();

				}
				else
				{
					lock.unlock();
					std::this_thread::sleep_for(std::chrono::milliseconds(100));
				}
			}
			
		}
	}));
}

void WtHftRtTicker::stop()
{
	_stopped = true;
	if (_thrd && _thrd->joinable())
		_thrd->join();
}
