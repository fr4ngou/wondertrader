#pragma once

#include "../../Includes/WTSObject.hpp"

namespace guanheng::qmt
{
// WT 缓存可在回调工作线程退出后才释放对象；使用原生引用计数的堆所有权。
template<class T> class RetainedValue : public T
{
public:
    void release() override { wtp::WTSObject::release(); }
};
}
