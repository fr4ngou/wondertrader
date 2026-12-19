/*!
 * \file WtHftEngine.cpp
 * \project	WonderTrader
 *
 * \author Wesley
 * \date 2020/03/30
 * 
 * \brief 
 */
#define WIN32_LEAN_AND_MEAN

#include "WtHftEngine.h"
#include "WtHftTicker.h"
#include "WtDaySessionTicker.h"
#include "WtDtMgr.h"
#include "TraderAdapter.h"
#include "WtHelper.h"

#include "../Share/decimal.h"
#include "../Share/CodeHelper.hpp"

#include "../Includes/WTSVariant.hpp"
#include "../Includes/WTSContractInfo.hpp"

#include "../WTSTools/WTSLogger.h"

#include <rapidjson/document.h>
#include <rapidjson/prettywriter.h>
namespace rj = rapidjson;

USING_NS_WTP;

WtHftEngine::WtHftEngine()
	: _cfg(NULL)
	, _tm_ticker(NULL)
{
}


WtHftEngine::~WtHftEngine()
{
	_day_ticker.reset();
	if (_tm_ticker)
	{
		_tm_ticker->stop();
		delete _tm_ticker;
		_tm_ticker = NULL;
	}

	if (_cfg)
		_cfg->release();
}

void WtHftEngine::init(WTSVariant* cfg, IBaseDataMgr* bdMgr, WtDtMgr* dataMgr, IHotMgr* hotMgr, EventNotifier* notifier /* = NULL */)
{
	WtEngine::init(cfg, bdMgr, dataMgr, hotMgr, notifier);

	_cfg = cfg;
	_cfg->retain();
}

void WtHftEngine::init_contexts()
{
	for (auto it = _ctx_map.begin(); it != _ctx_map.end(); it++)
	{
		HftContextPtr& ctx = (HftContextPtr&)it->second;
		ctx->on_init();
	}
}

void WtHftEngine::on_init()
{
	// The day-session ticker initializes the Reader and clock before the strategy.
	if (_day_ticker)
		init_contexts();
}

void WtHftEngine::run()
{
	WTSVariant* cfgProd = _cfg->get("product");
	const auto session = cfgProd->getCString("session");
	const bool rollover = cfgProd->getBoolean("rollover");
	_data_mgr->enable_trading_day_rollover(rollover);
	if (rollover)
	{
		auto ticker = std::make_unique<WtDaySessionTicker>(this);
		ticker->init(_data_mgr->reader(), session);
		_day_ticker = std::move(ticker);
	}
	else
	{
		init_contexts();
		_tm_ticker = new WtHftRtTicker(this);
		_tm_ticker->init(_data_mgr->reader(), session);
	}

	//启动之前,先把运行中的策略落地
	{
		rj::Document root(rj::kObjectType);
		rj::Document::AllocatorType &allocator = root.GetAllocator();

		rj::Value jStraList(rj::kArrayType);
		for (auto& m : _ctx_map)
		{
			const HftContextPtr& ctx = m.second;
			jStraList.PushBack(rj::Value(ctx->name(), allocator), allocator);
		}

		root.AddMember("marks", jStraList, allocator);

		rj::Value jChnlList(rj::kArrayType);
		for (auto& m : _adapter_mgr->getAdapters())
		{
			const TraderAdapterPtr& adapter = m.second;
			jChnlList.PushBack(rj::Value(adapter->id(), allocator), allocator);
		}

		root.AddMember("channels", jChnlList, allocator);

		root.AddMember("engine", rj::Value("HFT", allocator), allocator);

		std::string filename = WtHelper::getBaseDir();
		filename += "marker.json";

		rj::StringBuffer sb;
		rj::PrettyWriter<rj::StringBuffer> writer(sb);
		root.Accept(writer);
		StdFile::write_file_content(filename.c_str(), sb.GetString());
	}

	if (_day_ticker)
		_day_ticker->run();
	else
		_tm_ticker->run();
}

void WtHftEngine::handle_push_quote(WTSTickData* newTick)
{
	if (_day_ticker)
		_day_ticker->on_tick(newTick);
	else if (_tm_ticker)
		_tm_ticker->on_tick(newTick);
}

void WtHftEngine::handle_push_order_detail(WTSOrdDtlData* curOrdDtl)
{
	const char* stdCode = curOrdDtl->code();
	SubList sids;
	{
		StdUniqueLock lock(_mtx_sub);
		auto sit = _orddtl_sub_map.find(stdCode);
		if (sit == _orddtl_sub_map.end())
			return;
		sids = sit->second;
	}
	for (auto it = sids.begin(); it != sids.end(); it++)
	{
		//By Wesley @ 2022.02.07
		//Level2数据一般用于HFT场景，所以不做复权处理
		//所以不读取订阅标记
		uint32_t sid = it->first;
		auto cit = _ctx_map.find(sid);
		if (cit != _ctx_map.end())
		{
			HftContextPtr& ctx = (HftContextPtr&)cit->second;
			ctx->on_order_detail(stdCode, curOrdDtl);
		}
	}
}

void WtHftEngine::handle_push_order_queue(WTSOrdQueData* curOrdQue)
{
	const char* stdCode = curOrdQue->code();
	SubList sids;
	{
		StdUniqueLock lock(_mtx_sub);
		auto sit = _ordque_sub_map.find(stdCode);
		if (sit == _ordque_sub_map.end())
			return;
		sids = sit->second;
	}
	for (auto it = sids.begin(); it != sids.end(); it++)
	{
		//By Wesley @ 2022.02.07
		//Level2数据一般用于HFT场景，所以不做复权处理
		//所以不读取订阅标记
		uint32_t sid = it->first;
		auto cit = _ctx_map.find(sid);
		if (cit != _ctx_map.end())
		{
			HftContextPtr& ctx = (HftContextPtr&)cit->second;
			ctx->on_order_queue(stdCode, curOrdQue);
		}
	}
}

void WtHftEngine::handle_push_transaction(WTSTransData* curTrans)
{
	const char* stdCode = curTrans->code();
	SubList sids;
	{
		StdUniqueLock lock(_mtx_sub);
		auto sit = _trans_sub_map.find(stdCode);
		if (sit == _trans_sub_map.end())
			return;
		sids = sit->second;
	}
	for (auto it = sids.begin(); it != sids.end(); it++)
	{
		//By Wesley @ 2022.02.07
		//Level2数据一般用于HFT场景，所以不做复权处理
		//所以不读取订阅标记
		uint32_t sid = it->first;
		auto cit = _ctx_map.find(sid);
		if (cit != _ctx_map.end())
		{
			HftContextPtr& ctx = (HftContextPtr&)cit->second;
			ctx->on_transaction(stdCode, curTrans);
		}
	}
}

void WtHftEngine::sub_order_detail(uint32_t sid, const char* stdCode)
{
	std::size_t length = strlen(stdCode);
	if (stdCode[length - 1] == SUFFIX_QFQ || stdCode[length - 1] == SUFFIX_HFQ)
		length--;

	StdUniqueLock lock(_mtx_sub);
	SubList& sids = _orddtl_sub_map[std::string(stdCode, length)];
	sids[sid] = std::make_pair(sid, 0);
}

void WtHftEngine::sub_order_queue(uint32_t sid, const char* stdCode)
{
	std::size_t length = strlen(stdCode);
	if (stdCode[length - 1] == SUFFIX_QFQ || stdCode[length - 1] == SUFFIX_HFQ)
		length--;

	StdUniqueLock lock(_mtx_sub);
	SubList& sids = _ordque_sub_map[std::string(stdCode, length)];
	sids[sid] = std::make_pair(sid, 0);
}

void WtHftEngine::sub_transaction(uint32_t sid, const char* stdCode)
{
	std::size_t length = strlen(stdCode);
	if (stdCode[length - 1] == SUFFIX_QFQ || stdCode[length - 1] == SUFFIX_HFQ)
		length--;

	StdUniqueLock lock(_mtx_sub);
	SubList& sids = _trans_sub_map[std::string(stdCode, length)];
	sids[sid] = std::make_pair(sid, 0);
}

void WtHftEngine::on_tick(const char* stdCode, WTSTickData* curTick)
{
	WtEngine::on_tick(stdCode, curTick);

	_data_mgr->handle_push_quote(stdCode, curTick);

	/*
	 *	By Wesley @ 2022.02.07
	 *	这里做了一个彻底的调整
	 *	第一，检查订阅标记，如果标记为0，即无复权模式，则直接按照原始代码触发ontick
	 *	第二，如果标记为1，即前复权模式，则将代码转成xxxx-，再触发ontick
	 *	第三，如果标记为2，即后复权模式，则将代码转成xxxx+，再把tick数据做一个修正，再触发ontick
	 */
	if(_ready)
	{
		SubList sids;
		{
			StdUniqueLock lock(_mtx_sub);
			auto sit = _tick_sub_map.find(stdCode);
			if (sit == _tick_sub_map.end())
				return;
			sids = sit->second;
		}
		for (auto it = sids.begin(); it != sids.end(); it++)
		{
			uint32_t sid = it->first;

			auto cit = _ctx_map.find(sid);
			if (cit != _ctx_map.end())
			{
				HftContextPtr& ctx = (HftContextPtr&)cit->second;
				uint32_t opt = it->second.second;

				if (opt == 0)
				{
					ctx->on_tick(stdCode, curTick);
				}
				else
				{
					std::string wCode = stdCode;
					wCode = fmt::format("{}{}", stdCode, opt == 1 ? SUFFIX_QFQ : SUFFIX_HFQ);
					if (opt == 1)
					{
						ctx->on_tick(wCode.c_str(), curTick);
					}
					else //(opt == 2)
					{
						WTSTickData* newTick = WTSTickData::create(curTick->getTickStruct());
						WTSTickStruct& newTS = newTick->getTickStruct();
						newTick->setContractInfo(curTick->getContractInfo());

						//这里做一个复权因子的处理
						double factor = get_exright_factor(stdCode, curTick->getContractInfo()->getCommInfo());
						newTS.open *= factor;
						newTS.high *= factor;
						newTS.low *= factor;
						newTS.price *= factor;

						{
							StdUniqueLock lock(_mtx_sub);
							_price_map[wCode] = newTS.price;
						}

						ctx->on_tick(wCode.c_str(), newTick);
						newTick->release();
					}
				}
			}
		}
	}
}

void WtHftEngine::on_bar(const char* stdCode, const char* period, uint32_t times, WTSBarStruct* newBar)
{
	thread_local static char key[64] = { 0 };
	fmtutil::format_to(key, "{}-{}-{}", stdCode, period, times);

	SubList sids;
	{
		StdUniqueLock lock(_mtx_sub);
		auto sit = _bar_sub_map.find(key);
		if (sit == _bar_sub_map.end())
			return;
		sids = sit->second;
	}
	for (auto it = sids.begin(); it != sids.end(); it++)
	{
		uint32_t sid = it->first;
		auto cit = _ctx_map.find(sid);
		if (cit != _ctx_map.end())
		{
			HftContextPtr& ctx = (HftContextPtr&)cit->second;
			ctx->on_bar(stdCode, period, times, newBar);
		}
	}
}

void WtHftEngine::on_session_begin()
{
	uint32_t curTDate = get_trading_date();
	WTSLogger::info("Trading day {} begun", curTDate);
	WtEngine::on_session_begin();

	for (auto it = _ctx_map.begin(); it != _ctx_map.end(); it++)
	{
		HftContextPtr& ctx = (HftContextPtr&)it->second;
		ctx->on_session_begin(curTDate);
	}

	if (_evt_listener)
		_evt_listener->on_session_event(curTDate, true);

	_ready = true;
}

void WtHftEngine::on_session_end()
{
	WtEngine::on_session_end();
	uint32_t curTDate = get_trading_date();

	for (auto it = _ctx_map.begin(); it != _ctx_map.end(); it++)
	{
		HftContextPtr& ctx = (HftContextPtr&)it->second;
		ctx->on_session_end(curTDate);
	}

	WTSLogger::info("Trading day {} ended", curTDate);
	if (_evt_listener)
		_evt_listener->on_session_event(curTDate, false);
}

void WtHftEngine::on_minute_end(uint32_t curDate, uint32_t curTime)
{
	//已去掉高频策略的on_schedule
	//for(auto& cit : _ctx_map)
	//{
	//	HftContextPtr& ctx = cit.second;
	//	ctx->on_schedule(curDate, curTime);
	//}
}

void WtHftEngine::addContext(HftContextPtr ctx)
{
	uint32_t sid = ctx->id();
	_ctx_map[sid] = ctx;
}

HftContextPtr WtHftEngine::getContext(uint32_t id)
{
	auto it = _ctx_map.find(id);
	if (it == _ctx_map.end())
		return HftContextPtr();

	return it->second;
}

WTSOrdQueSlice* WtHftEngine::get_order_queue_slice(uint32_t sid, const char* code, uint32_t count)
{
	return _data_mgr->get_order_queue_slice(code, count);
}

WTSOrdDtlSlice* WtHftEngine::get_order_detail_slice(uint32_t sid, const char* code, uint32_t count)
{
	return _data_mgr->get_order_detail_slice(code, count);
}

WTSTransSlice* WtHftEngine::get_transaction_slice(uint32_t sid, const char* code, uint32_t count)
{
	return _data_mgr->get_transaction_slice(code, count);
}