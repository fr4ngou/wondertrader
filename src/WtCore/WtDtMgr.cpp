/*!
 * \file WtDataManager.cpp
 * \project	WonderTrader
 *
 * \author Wesley
 * \date 2020/03/30
 * 
 * \brief 
 */
#include "WtDtMgr.h"
#include "WtEngine.h"
#include "WtHelper.h"

#include "../Share/StrUtil.hpp"
#include "../Share/CodeHelper.hpp"

#include "../Includes/WTSDataDef.hpp"
#include "../Includes/WTSVariant.hpp"

#include "../WTSTools/WTSLogger.h"
#include "../WTSTools/WTSDataFactory.h"
#include <algorithm>


WTSDataFactory g_dataFact;

WtDtMgr::WtDtMgr()
	: _reader(NULL)
	, _engine(NULL)
	, _loader(NULL)
	, _bars_cache(NULL)
	, _ticks_adjusted(NULL)
	, _rt_tick_map(NULL)
	, _force_cache(false)
{
}


WtDtMgr::~WtDtMgr()
{
	if (_bars_cache)
		_bars_cache->release();

	if (_ticks_adjusted)
		_ticks_adjusted->release();

	if (_rt_tick_map)
		_rt_tick_map->release();
}

bool WtDtMgr::initStore(WTSVariant* cfg)
{
	if (cfg == NULL)
		return false;

	std::string module = cfg->getCString("module");
	if (module.empty())
		module = WtHelper::getInstDir() + DLLHelper::wrap_module("WtDataStorage");
	else
		module = WtHelper::getInstDir() + DLLHelper::wrap_module(module.c_str());

	DllHandle hInst = DLLHelper::load_library(module.c_str());
	if(hInst == NULL)
	{
		WTSLogger::error("Loading data reader module {} failed", module.c_str());
		return false;
	}

	FuncCreateDataReader funcCreator = (FuncCreateDataReader)DLLHelper::get_symbol(hInst, "createDataReader");
	if(funcCreator == NULL)
	{
		WTSLogger::error("Loading data reader module {} failed, entrance function createDataReader not found", module.c_str());
		DLLHelper::free_library(hInst);
		return false;
	}

	_reader = funcCreator();
	if(_reader == NULL)
	{
		WTSLogger::error("Creating instance of data reader module {} failed", module.c_str());
		DLLHelper::free_library(hInst);
		return false;
	}

	_reader->init(cfg, this, _loader);

	return true;
}

bool WtDtMgr::init(WTSVariant* cfg, WtEngine* engine, bool bForceCache /* = false */)
{
	_engine = engine;

	_align_by_section = cfg->getBoolean("align_by_section");

	_force_cache = bForceCache;

	WTSLogger::info("Resampled bars will be aligned by section: {}", _align_by_section?"yes":" no");

	WTSLogger::info("Force to cache bars: {}", _force_cache ? "yes" : " no");

	return initStore(cfg->get("store"));
}

void WtDtMgr::init_trading_day(uint32_t day, bool closed)
{
	std::lock_guard<std::recursive_mutex> lock(_mtx_data);
	if (!_reader)
		return;
	if (closed)
		_reader->onTradingDayEnd(day);
	else
		_reader->onTradingDayBegin(day);
}

void WtDtMgr::begin_trading_day(uint32_t day)
{
	std::lock_guard<std::recursive_mutex> lock(_mtx_data);
	if (!_reader || _bar_day == day)
		return;
	_bar_day = day;
	_reader->onTradingDayBegin(day);
	if (_bars_cache)
		_bars_cache->clear();
	if (_rt_tick_map)
		_rt_tick_map->clear();
	if (_ticks_adjusted)
		_ticks_adjusted->clear();

	// Restore existing subscription caches before the new day can publish its first bar.
	for (auto& entry : _bar_requests)
	{
		auto& req = entry.second;
		req.lastInput = req.lastOutput = 0;
		req.needsHistory = true;
		auto slice = get_kline_slice(req.code.c_str(), req.period, req.times, req.count);
		if (slice)
			slice->release();
	}
}

void WtDtMgr::end_trading_day(uint32_t day)
{
	std::lock_guard<std::recursive_mutex> lock(_mtx_data);
	if (_reader)
		_reader->onTradingDayEnd(day);
}

bool WtDtMgr::has_trading_day_close_bars(uint32_t day, uint32_t closeTime)
{
	std::lock_guard<std::recursive_mutex> lock(_mtx_data);
	return !_reader || _reader->hasTradingDayCloseBars(day, closeTime);
}

void WtDtMgr::on_minute_end(uint32_t uDate, uint32_t uTime, uint32_t endTDate)
{
	std::vector<NotifyItem> pending;
	{
		std::lock_guard<std::recursive_mutex> lock(_mtx_data);
		if (!_reader)
			return;
		struct DeferGuard
		{
			bool& flag;
			~DeferGuard() { flag = false; }
		} defer{ _defer_bar_notifies };
		_defer_bar_notifies = true;
		_reader->onMinuteEnd(uDate, uTime, endTDate);
		pending.swap(_bar_notifies);
	}
	if (pending.empty())
		return;

	WTSLogger::debug("All bars updated, on_bar will be triggered");
	for (NotifyItem& item : pending)
	{
		_engine->on_bar(item._code, item._period, item._times, &item._newBar);
	}
}

bool WtDtMgr::reload_adjustment_factors()
{
	std::lock_guard<std::recursive_mutex> lock(_mtx_data);
	if (!_rollover || !_reader || !_reader->reloadAdjustmentFactors())
		return false;
	if (_ticks_adjusted)
		_ticks_adjusted->clear();
	for (auto& entry : _bar_requests)
	{
		auto& req = entry.second;
		if (req.code.empty() || (req.code.back() != SUFFIX_QFQ && req.code.back() != SUFFIX_HFQ))
			continue;
		if (_bars_cache)
			_bars_cache->remove(entry.first);
		req.lastInput = 0;
		req.needsHistory = true;
	}
	return true;
}

void WtDtMgr::on_all_bar_updated(uint32_t updateTime)
{
	if (_defer_bar_notifies || _bar_notifies.empty())
		return;

	WTSLogger::debug("All bars updated, on_bar will be triggered");

	for (NotifyItem& item : _bar_notifies)
	{
		_engine->on_bar(item._code, item._period, item._times, &item._newBar);
	}

	_bar_notifies.clear();
}

IBaseDataMgr* WtDtMgr::get_basedata_mgr()
{ 
	return _engine->get_basedata_mgr(); 
}

IHotMgr* WtDtMgr::get_hot_mgr() 
{ 
	return _engine->get_hot_mgr(); 
}

WtDtMgr::ClockSnapshotGuard::ClockSnapshotGuard(WtDtMgr& m)
	: mgr(m), prev(m._clock_snapshot)
{
	uint32_t date = 0, minTime = 0, secs = 0;
	if (mgr._engine)
		mgr._engine->get_clock_snapshot(date, minTime, secs);
	mgr._clock_snapshot = { true, date, minTime, secs };
}

WtDtMgr::ClockSnapshotGuard::~ClockSnapshotGuard()
{
	mgr._clock_snapshot = prev;
}

uint32_t WtDtMgr::get_date() 
{ 
	std::lock_guard<std::recursive_mutex> lock(_mtx_data);
	return _clock_snapshot.active ? _clock_snapshot.date : _engine->get_date(); 
}

uint32_t WtDtMgr::get_min_time()
{ 
	std::lock_guard<std::recursive_mutex> lock(_mtx_data);
	return _clock_snapshot.active ? _clock_snapshot.minTime : _engine->get_min_time(); 
}

uint32_t WtDtMgr::get_secs() 
{ 
	std::lock_guard<std::recursive_mutex> lock(_mtx_data);
	return _clock_snapshot.active ? _clock_snapshot.secs : _engine->get_secs(); 
}

void WtDtMgr::reader_log(WTSLogLevel ll, const char* message)
{
	WTSLogger::log_raw(ll, message);
}

void WtDtMgr::on_bar(const char* code, WTSKlinePeriod period, WTSBarStruct* newBar)
{
	std::lock_guard<std::recursive_mutex> lock(_mtx_data);
	std::string key_pattern = fmt::format("{}-{}", code, period);

	char speriod;
	uint32_t times = 1;
	switch (period)
	{
	case KP_Minute1:
		speriod = 'm';
		times = 1;
		break;
	case KP_Minute5:
		speriod = 'm';
		times = 5;
		break;
	default:
		speriod = 'd';
		times = 1;
		break;
	}

	if(_subed_basic_bars.find(key_pattern) != _subed_basic_bars.end())
	{
		//如果是基础周期, 直接触发on_bar事件
		//_engine->on_bar(code, speriod.c_str(), times, newBar);
		//更新完K线以后, 统一通知交易引擎
		_bar_notifies.emplace_back(NotifyItem(code, speriod, times, newBar));
	}

	// An unavailable history load cannot remove a subscription. Start a series from
	// live data and allow a larger get_kline_slice to rehydrate the window later.
	if (_rollover && _bars_cache)
	{
		for (const auto& entry : _bar_requests)
		{
			const auto& req = entry.second;
			if (req.code != code || req.period != period || _bars_cache->get(entry.first))
				continue;
			auto data = WTSKlineData::create(code, 0);
			data->setPeriod(period, req.times);
			data->setClosed(true);
			_bars_cache->add(entry.first, data, false);
		}
	}

	//然后再处理非基础周期
	if (_bars_cache == NULL || _bars_cache->size() == 0)
		return;
	
	WTSSessionInfo* sInfo = _engine->get_session_info(code, true);

	for (auto it = _bars_cache->begin(); it != _bars_cache->end(); it++)
	{
		const auto& key = it->first;
		if (key.compare(0, key_pattern.size(), key_pattern) != 0
			|| key.size() <= key_pattern.size() || key[key_pattern.size()] != '-')
			continue;

		WTSKlineData* kData = (WTSKlineData*)it->second;
		if(kData->times() != 1)
		{
			auto request = _rollover ? _bar_requests.find(key) : _bar_requests.end();
			if (request != _bar_requests.end())
			{
				auto& state = request->second;
				auto stamp = [period](const WTSBarStruct& bar) { return period == KP_DAY ? uint64_t(bar.date) : bar.time; };
				const auto input = stamp(*newBar);
				WTSBarStruct* closed = nullptr;
				if (input > state.lastInput)
				{
					g_dataFact.updateKlineData(kData, newBar, sInfo, _align_by_section);
					state.lastInput = input;
					if (kData->size() && kData->isClosed())
						closed = kData->at(-1);
				}
				else
				{
					// The snapshot already aggregated this input. Preserve the event for
					// an already completed bucket without counting its input a second time.
					auto& bars = kData->getDataRef();
					auto bar = std::lower_bound(bars.begin(), bars.end(), input,
						[&](const WTSBarStruct& row, uint64_t value) { return stamp(row) < value; });
					if (bar != bars.end() && stamp(*bar) == input)
						closed = &*bar;
				}
				if (closed && stamp(*closed) > state.lastOutput)
				{
					state.lastOutput = stamp(*closed);
					_bar_notifies.emplace_back(NotifyItem(code, speriod, times * kData->times(), closed));
				}
				continue;
			}
			g_dataFact.updateKlineData(kData, newBar, sInfo, _align_by_section);
			if (kData->isClosed())
			{
				//如果基础周期K线的时间和自定义周期K线的时间一致, 说明K线关闭了
				//这里也要触发on_bar事件
				WTSBarStruct* lastBar = kData->at(-1);
				//_engine->on_bar(code, speriod.c_str(), times, lastBar);
				//更新完K线以后, 统一通知交易引擎
				_bar_notifies.emplace_back(NotifyItem(code, speriod, times*kData->times(), lastBar));
			}
		}
		else
		{
			//如果是强制缓存的一倍周期，直接压到缓存队列里
			if (!_rollover || !kData->size()
				|| (period == KP_DAY ? kData->at(-1)->date < newBar->date : kData->at(-1)->time < newBar->time))
				kData->getDataRef().emplace_back(*newBar);
			_bar_notifies.emplace_back(NotifyItem(code, speriod, times, newBar));
		}
	}
}

void WtDtMgr::handle_push_quote(const char* stdCode, WTSTickData* newTick)
{
	if (newTick == NULL)
		return;

	std::lock_guard<std::recursive_mutex> lock(_mtx_data);
	if (_rt_tick_map == NULL)
		_rt_tick_map = DataCacheMap::create();

	_rt_tick_map->add(stdCode, newTick, true);

	if(_ticks_adjusted != NULL)
	{
		WTSHisTickData* tData = (WTSHisTickData*)_ticks_adjusted->get(stdCode);
		if (tData == NULL)
			return;

		if (tData->isValidOnly() && newTick->volume() == 0)
			return;

		tData->appendTick(newTick->getTickStruct());
	}
}

WTSTickData* WtDtMgr::grab_last_tick(const char* code)
{
	std::lock_guard<std::recursive_mutex> lock(_mtx_data);
	if (_rt_tick_map == NULL)
		return NULL;

	WTSTickData* curTick = (WTSTickData*)_rt_tick_map->get(code);
	if (curTick == NULL)
		return NULL;

	curTick->retain();
	return curTick;
}

double WtDtMgr::get_adjusting_factor(const char* stdCode, uint32_t uDate)
{
	std::lock_guard<std::recursive_mutex> lock(_mtx_data);
	if (_reader)
		return _reader->getAdjFactorByDate(stdCode, uDate);

	return 1.0;
}

uint32_t WtDtMgr::get_adjusting_flag()
{
	static uint32_t flag = UINT_MAX;
	if(flag == UINT_MAX)
	{
		if (_reader)
			flag = _reader->getAdjustingFlag();
		else
			flag = 0;
	}

	return flag;
}

WTSTickSlice* WtDtMgr::get_tick_slice(const char* stdCode, uint32_t count, uint64_t etime /* = 0 */)
{
	std::lock_guard<std::recursive_mutex> lock(_mtx_data);
	ClockSnapshotGuard snap(*this);
	if (_reader == NULL)
		return NULL;

	/*
	 *	By Wesley @ 2022.02.11
	 *	这里要重新处理一下
	 *	如果是不复权或者前复权，则直接读取底层的实时缓存即可
	 */
	auto len = strlen(stdCode);
	bool isHFQ = (stdCode[len - 1] == SUFFIX_HFQ);

	//不是后复权，缓存直接用底层缓存
	if(!isHFQ)
		return _reader->readTickSlice(stdCode, count, etime);

	//先转成不带+的标准代码
	std::string pureStdCode(stdCode, len - 1);

	if (_ticks_adjusted == NULL)
		_ticks_adjusted = DataCacheMap::create();

	//如果缓存没有，先重新生成一下缓存
	auto it = _ticks_adjusted->find(pureStdCode);
	if (it == _ticks_adjusted->end())
	{
		//先读取全部tick数据
		double factor = _engine->get_exright_factor(stdCode, NULL);
		WTSTickSlice* slice = _reader->readTickSlice(pureStdCode.c_str(), 999999, etime);
		if (!slice)
			return nullptr;
		if (!slice->get_block_counts() || slice->empty())
		{
			slice->release();
			return nullptr;
		}
		std::vector<WTSTickStruct> ayTicks;
		ayTicks.resize(slice->size());
		std::size_t offset = 0;
		for (std::size_t bIdx = 0; bIdx < slice->get_block_counts(); bIdx++)
		{
			const auto size = slice->get_block_size(bIdx);
			if (size)
				memcpy(ayTicks.data() + offset, slice->get_block_addr(bIdx), size * sizeof(WTSTickStruct));
			offset += size;
		}
		slice->release();

		//缓存的数据做一个复权处理
		for (WTSTickStruct& tick : ayTicks)
		{
			tick.price *= factor;
			tick.open *= factor;
			tick.high *= factor;
			tick.low *= factor;
		}

		//添加到缓存中
		WTSHisTickData* hisTick = WTSHisTickData::create(stdCode, false, factor);
		hisTick->getDataRef().swap(ayTicks);
		_ticks_adjusted->add(pureStdCode, hisTick, false);
	}

	WTSHisTickData* hisTick = (WTSHisTickData*)_ticks_adjusted->get(pureStdCode);
	uint32_t curDate, curTime, curSecs;
	if (etime == 0)
	{
		curDate = get_date();
		curTime = get_min_time();
		curSecs = get_secs();

		etime = (uint64_t)curDate * 1000000000 + curTime * 100000 + curSecs;
	}
	else
	{
		//20190807124533900
		curDate = (uint32_t)(etime / 1000000000);
		curTime = (uint32_t)(etime % 1000000000) / 100000;
		curSecs = (uint32_t)(etime % 100000);
	}

	//比较时间的对象
	WTSTickStruct eTick;
	eTick.action_date = curDate;
	eTick.action_time = curTime * 100000 + curSecs;

	auto& ticks = hisTick->getDataRef();

	if (ticks.empty())
		return nullptr;
	auto end = std::upper_bound(ticks.data(), ticks.data() + ticks.size(), eTick,
		[](const WTSTickStruct& a, const WTSTickStruct& b) {
			return a.action_date != b.action_date ? a.action_date < b.action_date : a.action_time < b.action_time;
		});
	uint32_t cnt = min(static_cast<uint32_t>(end - ticks.data()), count);
	return cnt ? WTSTickSlice::create(stdCode, end - cnt, cnt) : nullptr;
}

WTSOrdQueSlice* WtDtMgr::get_order_queue_slice(const char* stdCode, uint32_t count, uint64_t etime /* = 0 */)
{
	std::lock_guard<std::recursive_mutex> lock(_mtx_data);
	ClockSnapshotGuard snap(*this);
	if (_reader == NULL)
		return NULL;

	return _reader->readOrdQueSlice(stdCode, count, etime);
}

WTSOrdDtlSlice* WtDtMgr::get_order_detail_slice(const char* stdCode, uint32_t count, uint64_t etime /* = 0 */)
{
	std::lock_guard<std::recursive_mutex> lock(_mtx_data);
	ClockSnapshotGuard snap(*this);
	if (_reader == NULL)
		return NULL;

	return _reader->readOrdDtlSlice(stdCode, count, etime);
}

WTSTransSlice* WtDtMgr::get_transaction_slice(const char* stdCode, uint32_t count, uint64_t etime /* = 0 */)
{
	std::lock_guard<std::recursive_mutex> lock(_mtx_data);
	ClockSnapshotGuard snap(*this);
	if (_reader == NULL)
		return NULL;

	return _reader->readTransSlice(stdCode, count, etime);
}

WTSKlineSlice* WtDtMgr::get_kline_slice(const char* stdCode, WTSKlinePeriod period, uint32_t times, uint32_t count, uint64_t etime /* = 0 */)
{
	std::lock_guard<std::recursive_mutex> lock(_mtx_data);
	ClockSnapshotGuard snap(*this);
	if (_reader == NULL)
		return NULL;

	thread_local static char key[64] = { 0 };
	fmtutil::format_to(key, "{}-{}", stdCode, (uint32_t)period);

	// 如果不强制缓存，并且重采样倍数为1，则直接读取slice返回
	if (times == 1 && !_force_cache)
	{
		_subed_basic_bars.insert(key);

		return _reader->readKlineSlice(stdCode, period, count, etime);
	}

	//只有非基础周期的会进到下面的步骤
	WTSSessionInfo* sInfo = _engine->get_session_info(stdCode, true);

	if (_bars_cache == NULL)
		_bars_cache = DataCacheMap::create();

	fmtutil::format_to(key, "{}-{}-{}", stdCode, (uint32_t)period, times);

	WTSKlineData* kData = (WTSKlineData*)_bars_cache->get(key);
	// A fallback series assembled from notifications has not passed the Reader's
	// history checks, even after its length reaches a strategy's requested count.
	auto request = _rollover ? _bar_requests.find(key) : _bar_requests.end();
	if (kData == NULL || kData->size() < count || (request != _bar_requests.end() && request->second.needsHistory))
	{
		uint32_t realCount = times==1 ? count: (count*times + times);
		WTSKlineSlice* rawData = _reader->readKlineSlice(stdCode, period, realCount, etime);
		uint64_t lastInput = 0;
		if (rawData != NULL && rawData->size() > 0)
		{
			if (_rollover)
			{
				const auto& last = *rawData->at(-1);
				lastInput = period == KP_DAY ? last.date : last.time;
			}
			if(times != 1)
			{
				kData = g_dataFact.extractKlineData(rawData, period, times, sInfo, true, _align_by_section);
			}
			else
			{
				kData = WTSKlineData::create(stdCode, rawData->size());
				kData->setPeriod(period, 1);
				kData->setClosed(true);
				WTSBarStruct* pBar = kData->getDataRef().data();
				for(uint32_t bIdx = 0; bIdx < rawData->get_block_counts(); bIdx++ )
				{
					memcpy(pBar, rawData->get_block_addr(bIdx), sizeof(WTSBarStruct)*rawData->get_block_size(bIdx));
					pBar += rawData->get_block_size(bIdx);
				}
			}
			
			rawData->release();
		}
		else
		{
			if (rawData)
				rawData->release();
			return NULL;
		}

		if (kData)
		{
			_bars_cache->add(key, kData, false);
			if (_rollover && count)
			{
				auto inserted = _bar_requests.emplace(key, BarRequest{stdCode, period, times, count});
				auto& state = inserted.first->second;
				state.count = std::max(state.count, count);
				state.lastInput = lastInput;
				state.needsHistory = false;
			}
			if(times != 1)
				WTSLogger::debug("{} bars of {} resampled every {} bars: {} -> {}", 
					PERIOD_NAME[period], stdCode, times, realCount, kData->size());
		}
	}

	/*
	 *	By Wesley @ 2023.03.03
	 *	当多周期K线跨越小节时，如果重启了组合
	 *	这个时候就会在启动的时候拉到一条未闭合的K线
	 *	但是未闭合的K线等一下还会重新推一遍
	 *	所以这里必须要做一个修正
	 *	只处理已经闭合的K线
	 */
	uint32_t closedSz = kData->size();
	if (closedSz > 0 && !kData->isClosed())
		closedSz--;

	int32_t sIdx = 0;
	uint32_t rtCnt = min(closedSz, count);
	sIdx = closedSz - rtCnt;
	WTSBarStruct* rtHead = kData->at(sIdx);
	WTSKlineSlice* slice = WTSKlineSlice::create(stdCode, period, times, rtHead, rtCnt);
	return slice;
}
