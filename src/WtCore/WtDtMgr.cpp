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
#include "../Share/BarHistory.hpp"

#include "../Includes/WTSDataDef.hpp"
#include "../Includes/WTSContractInfo.hpp"
#include "../Includes/WTSVariant.hpp"

#include "../WTSTools/WTSLogger.h"
#include "../WTSTools/WTSDataFactory.h"
#include <algorithm>
#include <cmath>
#include <cfloat>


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
		_last_closed_minute = uint64_t(uDate) * 10000 + uTime;
		pending.swap(_bar_notifies);
	}
	dispatch_bars(pending);
}

void WtDtMgr::on_all_bar_updated(uint32_t updateTime)
{
	std::vector<NotifyItem> pending;
	{
		auto lock = lock_data();
		// onMinuteEnd 同步回调时由外层在解锁后统一分发。
		if (_defer_bar_notifies)
			return;
		pending.swap(_bar_notifies);
	}
	dispatch_bars(pending);
}

void WtDtMgr::dispatch_bars(std::vector<NotifyItem>& pending)
{
	if (pending.empty())
		return;

	WTSLogger::debug("All bars updated, on_bar will be triggered");
	for (NotifyItem& item : pending)
	{
		_engine->on_bar(item._code, item._period, item._times, &item._newBar);
	}
}

IBaseDataMgr* WtDtMgr::get_basedata_mgr()
{ 
	return _engine->get_basedata_mgr(); 
}

IHotMgr* WtDtMgr::get_hot_mgr() 
{ 
	return _engine->get_hot_mgr(); 
}

WtDtMgr::ClockSnapshotGuard::ClockSnapshotGuard(WtDtMgr& m, bool closedBars)
	: mgr(m), prev(m._clock_snapshot)
{
	uint32_t date = 0, minTime = 0, secs = 0, rawTime = 0;
	if (mgr._engine)
		mgr._engine->get_clock_snapshot(date, minTime, secs, nullptr, &rawTime);
	if (closedBars)
	{
		// Tick 09:30 对应 WT 调度分钟 09:31，此时 DMB 尾行仍在形成。
		// 分钟闭合回调早于下一笔 Tick 校时，回调内必须能读到刚闭合的行。
		minTime = rawTime;
		if (mgr._last_closed_minute / 10000 == date)
			minTime = std::max(minTime, uint32_t(mgr._last_closed_minute % 10000));
	}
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
	std::string key_pattern = fmt::format("{}-{}", code, (uint32_t)period);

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

	// 订阅按“证券-基础周期-倍数”排序。只遍历本次更新涉及的倍数，不扫描其他证券。
	if (!_bars_cache)
		return;
	key_pattern += '-';
	WTSSessionInfo* sInfo = _engine->get_session_info(code, true);
	for (auto it = _bar_requests.lower_bound(key_pattern); it != _bar_requests.end(); ++it)
	{
		const auto& key = it->first;
		if (key.compare(0, key_pattern.size(), key_pattern) != 0)
			break;
		auto& state = it->second;
		if (state.period != period || state.code != code)
			continue;
		auto* kData = static_cast<WTSKlineData*>(_bars_cache->get(key));
		if (!kData)
		{
			// 首次读取时历史可能尚未就绪，保留订阅并从实时数据开始累积。
			kData = WTSKlineData::create(code, 0);
			kData->setPeriod(period, state.times);
			kData->setClosed(true);
			_bars_cache->add(key, kData, false);
			state.needsHistory = true;
		}
		if(kData->times() != 1)
		{
			if (state.cash)
			{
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
			if (!state.cash || !kData->size()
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

		auto tick = newTick->getTickStruct();
		if (adjust_tick(tick, _engine->get_exright_factor(stdCode)))
			tData->getDataRef().emplace_back(tick);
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
	return _reader ? _reader->getAdjustingFlag() : 0;
}

// 回调、缓存追加和首次读取使用相同的后复权规则。
bool WtDtMgr::adjust_tick(WTSTickStruct& tick, double factor)
{
	if (!(factor > 0 && factor < DBL_MAX))
		return false;
	tick.open *= factor;
	tick.high *= factor;
	tick.low *= factor;
	tick.price *= factor;
	tick.settle_price *= factor;
	tick.pre_close *= factor;
	tick.pre_settle *= factor;

	const uint32_t flag = get_adjusting_flag();
	if (flag & 1)
	{
		tick.total_volume /= factor;
		tick.volume /= factor;
	}
	if (flag & 2)
	{
		tick.total_turnover *= factor;
		tick.turn_over *= factor;
	}
	if (flag & 4)
	{
		tick.open_interest /= factor;
		tick.diff_interest /= factor;
		tick.pre_interest /= factor;
	}
	return std::isfinite(tick.price) && std::isfinite(tick.open) && std::isfinite(tick.high)
		&& std::isfinite(tick.low) && std::isfinite(tick.pre_close) && std::isfinite(tick.pre_settle)
		&& std::isfinite(tick.settle_price) && std::isfinite(tick.volume) && std::isfinite(tick.total_volume)
		&& std::isfinite(tick.turn_over) && std::isfinite(tick.total_turnover)
		&& std::isfinite(tick.open_interest) && std::isfinite(tick.diff_interest) && std::isfinite(tick.pre_interest);
}

WTSTickSlice* WtDtMgr::get_tick_slice(const char* stdCode, uint32_t count, uint64_t etime /* = 0 */)
{
	std::lock_guard<std::recursive_mutex> lock(_mtx_data);
	ClockSnapshotGuard snap(*this);
	if (!_reader || !stdCode || !*stdCode || !count)
		return nullptr;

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
		double factor = _engine->get_exright_factor(pureStdCode.c_str());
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
			if (!adjust_tick(tick, factor))
				return nullptr;

		WTSHisTickData* hisTick = WTSHisTickData::create(stdCode, false, 1.0);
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
	if (!_reader || !times || !count)
		return nullptr;

	const auto* commodity = _engine->get_commodity_info(stdCode);
	const bool cash = commodity && BarHistory::isCashEquity(commodity->getExchg(), commodity->getProduct());
	ClockSnapshotGuard snap(*this, cash);
	// SEL 指定截止时间时，单独取截至该时刻的快照。不得复用或替换实时缓存。
	const bool snapshot = etime && cash;
	const uint64_t live = snapshot ? uint64_t(get_date()) * 10000 + get_min_time() : 0;
	// SEL 显式传当前调度分钟时，按实时取线处理。
	const uint64_t cutoff = snapshot && etime == live ? 0 : etime;
	std::string key = fmt::format("{}-{}", stdCode, (uint32_t)period);
	// 如果不强制缓存，并且重采样倍数为1，则直接读取slice返回
	if (times == 1 && !_force_cache)
	{
		_subed_basic_bars.insert(key);
		auto fetch = [&] { return _reader->readKlineSlice(stdCode, period, count, cutoff); };
		return snapshot ? getOwnedSlice(*_engine, fetch).release() : fetch();
	}

	//只有非基础周期的会进到下面的步骤
	WTSSessionInfo* sInfo = _engine->get_session_info(stdCode, true);

	if (_bars_cache == NULL)
		_bars_cache = DataCacheMap::create();

	key += fmt::format("-{}", times);
	auto* kData = static_cast<WTSKlineData*>(_bars_cache->get(key));
	// 首次取线为空也要记住请求，避免下一根实时线无人接收。
	auto request = _bar_requests.find(key);
	if (request == _bar_requests.end())
	{
		request = _bar_requests.emplace(key, BarRequest{stdCode, period, times}).first;
		request->second.cash = cash;
	}
	auto& state = request->second;
	auto release = [](WTSKlineData* data) { data->release(); };
	std::unique_ptr<WTSKlineData, decltype(release)> temporary(nullptr, release);
	auto closedCount = [](const WTSKlineData* data) {
		const auto size = data->size();
		return size && !data->isClosed() ? size - 1 : size;
	};
	// 日线没有分钟通知。收盘后即使请求根数不变，也要让 Reader 判断当天行是否已可见。
	const bool atClose = state.cash && period == KP_DAY && sInfo && get_min_time() >= sInfo->getCloseTime()
		&& kData && kData->size() && kData->at(-1)->date < get_date();
	if (snapshot || !kData || closedCount(kData) < count || state.needsHistory || atClose)
	{
		uint32_t realCount = times==1 ? count: (count*times + times);
		// 快照仅向实时缓存交接当日未闭合的末根。
		auto savePending = [&](WTSKlineData* source, uint64_t through) {
			if (!source || !source->size() || source->isClosed() || through < state.lastInput
				|| source->at(-1)->date != get_date())
				return;
			auto* pending = WTSKlineData::create(stdCode, 0);
			pending->setPeriod(period, times);
			pending->appendBar(*source->at(-1));
			pending->setClosed(false);
			_bars_cache->add(key, pending, false);
			state.lastInput = through;
			state.needsHistory = true;
		};
		// 旧快照也会建立实时订阅。只用本地当前分钟预热，不能拿旧快照续算。
		if (snapshot && cutoff && live && !kData && times > 1 && period != KP_DAY)
		{
			auto* local = _reader->readKlineSlice(stdCode, period, times, live);
			if (local && local->size())
			{
				temporary.reset(g_dataFact.extractKlineData(local, period, times, sInfo, true, _align_by_section));
				savePending(temporary.get(), local->at(-1)->time);
			}
			if (local)
				local->release();
		}
		WTSKlineSlice* rawData = _reader->readKlineSlice(stdCode, period, realCount, cutoff);
		uint64_t lastInput = 0;
		if (rawData != NULL && rawData->size() > 0)
		{
			if (state.cash)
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

		if (!kData)
			return nullptr;
		if (snapshot)
		{
			temporary.reset(kData);
			if (period != KP_DAY && !cutoff)
				savePending(kData, lastInput);
		}
		else
		{
			_bars_cache->add(key, kData, false);
			state.lastInput = lastInput;
			state.needsHistory = false;
		}
		if (times != 1)
			WTSLogger::debug("{} bars of {} resampled every {} bars: {} -> {}",
				PERIOD_NAME[period], stdCode, times, realCount, kData->size());
	}

	/*
	 *	By Wesley @ 2023.03.03
	 *	当多周期K线跨越小节时，如果重启了组合
	 *	这个时候就会在启动的时候拉到一条未闭合的K线
	 *	但是未闭合的K线等一下还会重新推一遍
	 *	所以这里必须要做一个修正
	 *	只处理已经闭合的K线
	 */
	const auto closedSz = closedCount(kData);

	if (!closedSz)
		return nullptr;
	uint32_t rtCnt = min(closedSz, count);
	uint32_t sIdx = closedSz - rtCnt;
	WTSBarStruct* rtHead = kData->at(sIdx);
	auto fetch = [&] { return WTSKlineSlice::create(stdCode, period, times, rtHead, rtCnt); };
	return snapshot ? getOwnedSlice(*_engine, fetch).release() : fetch();
}
