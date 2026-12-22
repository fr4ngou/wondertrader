/*!
 * \file WTSObject.hpp
 * \project	WonderTrader
 *
 * \author Wesley
 * \date 2020/03/30
 * 
 * \brief Wt基础Object定义
 */
#pragma once
#include <stdint.h>
#include <atomic>
#include <boost/smart_ptr/detail/spinlock.hpp>

#include "WTSMarcos.h"
#include "../Share/ObjectPool.hpp"
#include "../Share/SpinMutex.hpp"

NS_WTP_BEGIN
class WTSObject
{
public:
	WTSObject() :m_uRefs(1){}
	virtual ~WTSObject(){}

public:
	inline uint32_t		retain(){ return m_uRefs.fetch_add(1) + 1; }

	virtual void	release()
	{
		if (m_uRefs == 0)
			return;

		try
		{
			uint32_t cnt = m_uRefs.fetch_sub(1);
			if (cnt == 1)
			{
				delete this;
			}
		}
		catch(...)
		{

		}
	}

	inline bool			isSingleRefs() { return m_uRefs == 1; }

	inline uint32_t		retainCount() { return m_uRefs; }

protected:
	volatile std::atomic<uint32_t>	m_uRefs;
};

template<typename T>
class WTSPoolObject : public WTSObject
{
private:
	// The allocating thread and each live object own one reference to its pool.
	// A retained trade report can be released after the broker thread exits.
	struct MyPool : ObjectPool<T>
	{
		SpinMutex mutex;
		size_t owners = 1;
	};
	struct ThreadPool
	{
		MyPool* pool = new MyPool();
		~ThreadPool()
		{
			pool->mutex.lock();
			const bool last = --pool->owners == 0;
			pool->mutex.unlock();
			if (last)
				delete pool;
		}
	};

	MyPool* _pool;
	SpinMutex* _mutex;

public:
	WTSPoolObject():_pool(NULL), _mutex(NULL){}
	virtual ~WTSPoolObject() {}

	static T* allocate()
	{
		thread_local ThreadPool local;
		auto* pool = local.pool;
		SpinLock guard(pool->mutex);
		T* ret = pool->construct();
		if (ret)
		{
			++pool->owners;
			ret->_pool = pool;
			ret->_mutex = &pool->mutex;
		}
		return ret;
	}

public:
	virtual void release() override
	{
		if (m_uRefs == 0)
			return;

		try
		{
			uint32_t cnt = m_uRefs.fetch_sub(1);
			if (cnt == 1)
			{
				auto* pool = _pool;
				auto* mutex = _mutex;
				mutex->lock();
				pool->destroy(static_cast<T*>(this));
				const bool last = --pool->owners == 0;
				mutex->unlock();
				if (last)
					delete pool;
			}
		}
		catch (...)
		{

		}
	}
};
NS_WTP_END
