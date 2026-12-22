#pragma once
#include "../Includes/WTSDataDef.hpp"

namespace wtp
{
	// 用于需要在创建线程退出后仍被缓存的对象，不依赖 WT 的线程局部池。
	template<class T> class RetainedValue : public T
	{
	public:
		void release() override { WTSObject::release(); }
	};

	inline WTSTickData* retainedTick(const WTSTickStruct& data)
	{
		auto tick = new RetainedValue<WTSTickData>();
		tick->getTickStruct() = data;
		return tick;
	}
}
