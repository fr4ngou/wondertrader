#pragma once

#include <memory>

namespace guanheng::qmt
{

template<class T> struct Release
{
    void operator()(T* object) const { if (object) object->release(); }
};

template<class T> using WtRef = std::unique_ptr<T, Release<T>>;

enum class ReadStatus { Empty, Data, Disconnected };

}
