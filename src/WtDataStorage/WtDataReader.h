#pragma once
#include <string>
#include <map>
#include <vector>
#include <stdint.h>

#include "DataDefine.h"

#include "../Includes/FasterDefs.h"
#include "../Includes/IDataReader.h"

#include "../Share/BoostMappingFile.hpp"

NS_WTP_BEGIN

typedef std::shared_ptr<BoostMappingFile> BoostMFPtr;

class WtDataReader : public IDataReader
{
public:
	WtDataReader();
	virtual ~WtDataReader();

private:
	template<class Block, class Item>
	struct RealtimeBlock
	{
		Block* _block = nullptr;
		BoostMFPtr _file;
		uint32_t _last_cap = 0;

		// 只使用本次校验过的记录数。Writer 可能在校验后扩容并追加新记录。
		bool readSize(BlockType kind, uint32_t& size, bool checkFormat = false) const
		{
			if (!_block || _last_cap != _block->_capacity
				|| _last_cap > (_file->size() - sizeof(Block)) / sizeof(Item))
				return false;
			if (checkFormat && (_block->_type != kind
				|| _block->_version != BLOCK_VERSION_RAW_V2 || memcmp(_block->_blk_flag, BLK_FLAG, FLAG_SIZE)))
				return false;
			size = _block->_size;
			return size <= _last_cap;
		}
	};

	using RTKlineBlockPair = RealtimeBlock<RTKlineBlock, WTSBarStruct>;
	using TickBlockPair = RealtimeBlock<RTTickBlock, WTSTickStruct>;
	using TransBlockPair = RealtimeBlock<RTTransBlock, WTSTransStruct>;
	using OrdDtlBlockPair = RealtimeBlock<RTOrdDtlBlock, WTSOrdDtlStruct>;
	using OrdQueBlockPair = RealtimeBlock<RTOrdQueBlock, WTSOrdQueStruct>;

	wt_hashmap<std::string, RTKlineBlockPair> _rt_min1_map, _rt_min5_map;
	wt_hashmap<std::string, TickBlockPair> _rt_tick_map;
	wt_hashmap<std::string, TransBlockPair> _rt_trans_map;
	wt_hashmap<std::string, OrdDtlBlockPair> _rt_orddtl_map;
	wt_hashmap<std::string, OrdQueBlockPair> _rt_ordque_map;

	template<class Block, class Item>
	std::pair<Block*, uint32_t> getRealtimeBlock(wt_hashmap<std::string, RealtimeBlock<Block, Item>>& files,
		const char* subdir, BlockType kind, const char* exchg, const char* code, bool checkFormat = false);

	typedef struct _HisTBlockPair
	{
		HisTickBlock*	_block;
		uint64_t		_date;
		std::string		_buffer;

		_HisTBlockPair()
		{
			_block = NULL;
			_date = 0;
			_buffer.clear();
		}
	} HisTBlockPair;

	typedef wt_hashmap<std::string, HisTBlockPair>	HisTickBlockMap;

	typedef struct _HisTransBlockPair
	{
		HisTransBlock*	_block;
		uint64_t		_date;
		std::string		_buffer;

		_HisTransBlockPair()
		{
			_block = NULL;
			_date = 0;
			_buffer.clear();
		}
	} HisTransBlockPair;

	typedef wt_hashmap<std::string, HisTransBlockPair>	HisTransBlockMap;

	typedef struct _HisOrdDtlBlockPair
	{
		HisOrdDtlBlock*	_block;
		uint64_t		_date;
		std::string		_buffer;

		_HisOrdDtlBlockPair()
		{
			_block = NULL;
			_date = 0;
			_buffer.clear();
		}
	} HisOrdDtlBlockPair;

	typedef wt_hashmap<std::string, HisOrdDtlBlockPair>	HisOrdDtlBlockMap;

	typedef struct _HisOrdQueBlockPair
	{
		HisOrdQueBlock*	_block;
		uint64_t		_date;
		std::string		_buffer;

		_HisOrdQueBlockPair()
		{
			_block = NULL;
			_date = 0;
			_buffer.clear();
		}
	} HisOrdQueBlockPair;

	typedef wt_hashmap<std::string, HisOrdQueBlockPair>	HisOrdQueBlockMap;

	HisTickBlockMap		_his_tick_map;
	HisOrdDtlBlockMap	_his_orddtl_map;
	HisOrdQueBlockMap	_his_ordque_map;
	HisTransBlockMap	_his_trans_map;

private:
	std::pair<RTKlineBlock*, uint32_t> getRTKlineBlock(const char* exchg, const char* code, WTSKlinePeriod period, bool checkFormat);

	bool	cacheIntegratedBars(void* codeInfo, const std::string& key, const char* stdCode, WTSKlinePeriod period);
	bool	cacheAdjustedStkBars(void* codeInfo, const std::string& key, const char* stdCode, WTSKlinePeriod period, uint32_t limit);

	/*
	 *	将历史数据放入缓存
	 */
	bool	cacheHisBarsFromFile(void* codeInfo, const std::string& key, const char* stdCode, WTSKlinePeriod period, uint32_t limit);
	bool	cacheFinalBarsFromLoader(void* codeInfo, const std::string& key, const char* stdCode, WTSKlinePeriod period);


	bool	loadStkAdjFactorsFromFile(const char* adjfile);
	bool	loadStkAdjFactorsFromLoader();

public:
	virtual void init(WTSVariant* cfg, IDataReaderSink* sink, IHisDataLoader* loader = NULL) override;

	virtual void onMinuteEnd(uint32_t uDate, uint32_t uTime, uint32_t endTDate = 0) override;

	virtual WTSTickSlice*	readTickSlice(const char* stdCode, uint32_t count, uint64_t etime = 0) override;
	virtual WTSOrdDtlSlice*	readOrdDtlSlice(const char* stdCode, uint32_t count, uint64_t etime = 0) override;
	virtual WTSOrdQueSlice*	readOrdQueSlice(const char* stdCode, uint32_t count, uint64_t etime = 0) override;
	virtual WTSTransSlice*	readTransSlice(const char* stdCode, uint32_t count, uint64_t etime = 0) override;
	virtual WTSKlineSlice*	readKlineSlice(const char* stdCode, WTSKlinePeriod period, uint32_t count, uint64_t etime = 0) override;

	virtual double getAdjFactorByDate(const char* stdCode, uint32_t date = 0) override;

	virtual uint32_t getAdjustingFlag() override { return _adjust_flag; }

private:
	std::map<std::string, std::vector<uint32_t>> _session_closes;
	bool adjustStockBar(WTSBarStruct& bar, const std::string& raw, uint8_t adjustment);

	std::string		_rt_dir;
	std::string		_his_dir;
	IBaseDataMgr*	_base_data_mgr;
	IHotMgr*		_hot_mgr;

	//By Wesley @ 2022.08.15
	//复权标记，采用位运算表示，1|2|4,1表示成交量复权，2表示成交额复权，4表示总持复权，其他待定
	uint32_t		_adjust_flag;

	typedef struct _BarsList
	{
		std::string		_exchg;
		std::string		_code;
		WTSKlinePeriod	_period;
		uint32_t		_rt_cursor;
		std::string		_raw_code;

		std::vector<WTSBarStruct>	_bars;
		std::vector<WTSBarStruct> _adjusted_realtime;
		double			_factor;
		// 同一品种和周期共享闭合标签。非沪深股票/ETF 继续走原生路径。
		const std::vector<uint32_t>* _closes = nullptr;
		// 本地 DSB 缓存的有效历史根数（不含今天）。UINT_MAX 表示不按根数重读。
		uint32_t _archive_limit = UINT_MAX;
		using FileStamp = std::pair<uintmax_t, int64_t>;
		std::pair<FileStamp, FileStamp> _short_files{};
		uint64_t _notified_through = 0;

		_BarsList() :_rt_cursor(UINT_MAX), _factor(DBL_MAX){}
	} BarsList;

	bool loadRawBars(const char* code, WTSKlinePeriod period, std::string& buffer);
	bool readRawBars(BarsList& list, const std::string& rawCode, const std::string& path, uint32_t limit, std::string& buffer);
	double realtimeBackFactor(const BarsList& bars, uint32_t day);

	typedef wt_hashmap<std::string, BarsList> BarsCache;
	BarsCache	_bars_cache;

	uint64_t	_last_time;

	//除权因子
	typedef struct _AdjFactor
	{
		uint32_t	_date;
		double		_factor;
	} AdjFactor;
	typedef std::vector<AdjFactor> AdjFactorList;
	typedef wt_hashmap<std::string, AdjFactorList>	AdjFactorMap;
	AdjFactorMap	_adj_factors;
	const AdjFactorList& getAdjFactors(const char* code, const char* exchg, const char* pid);
	
};

NS_WTP_END