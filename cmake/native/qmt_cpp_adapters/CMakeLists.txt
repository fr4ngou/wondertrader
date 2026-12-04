cmake_minimum_required(VERSION 3.24)
project(QmtCppAdapters LANGUAGES CXX)

# 接受固定来源依赖解包后的模块布局，或已整理的 Boost 头文件根。
set(QMT_BOOST_ROOT "" CACHE PATH "Verified Boost source or include directory")
if(EXISTS "${QMT_BOOST_ROOT}/boost/smart_ptr/detail/spinlock.hpp")
  set(boost_includes "${QMT_BOOST_ROOT}")
elseif(EXISTS "${QMT_BOOST_ROOT}/libs/smart_ptr/include/boost/smart_ptr/detail/spinlock.hpp")
  file(GLOB boost_includes LIST_DIRECTORIES true "${QMT_BOOST_ROOT}/libs/*/include")
else()
  message(FATAL_ERROR "QMT_BOOST_ROOT must point to the verified Boost sources or include directory")
endif()

find_package(Threads REQUIRED)

get_filename_component(repo "${CMAKE_CURRENT_LIST_DIR}/../../.." ABSOLUTE)
add_library(QmtAdapterHeaders INTERFACE)
target_compile_features(QmtAdapterHeaders INTERFACE cxx_std_17)
target_link_libraries(QmtAdapterHeaders INTERFACE Threads::Threads)
target_include_directories(QmtAdapterHeaders INTERFACE "${repo}/src/QmtAdapters")
target_include_directories(QmtAdapterHeaders SYSTEM INTERFACE ${boost_includes})
if(MSVC)
  target_compile_options(QmtAdapterHeaders INTERFACE /utf-8 /EHsc)
endif()

add_library(ParserQMT MODULE "${repo}/src/QmtAdapters/parser/Parser.cpp")
add_library(TraderQMT MODULE "${repo}/src/QmtAdapters/trader/Trader.cpp")
foreach(plugin IN ITEMS ParserQMT TraderQMT)
  target_link_libraries(${plugin} PRIVATE QmtAdapterHeaders)
  set_target_properties(${plugin} PROPERTIES CXX_VISIBILITY_PRESET hidden VISIBILITY_INLINES_HIDDEN YES)
endforeach()

add_library(QmtHistoryLoader STATIC "${repo}/src/QmtAdapters/history/HistoryLoader.cpp")
target_link_libraries(QmtHistoryLoader PUBLIC QmtAdapterHeaders)
set_target_properties(QmtHistoryLoader PROPERTIES POSITION_INDEPENDENT_CODE YES)

include(CTest)
if(BUILD_TESTING)
  add_executable(QmtCppAdaptersProbe "${repo}/tests/integration/qmt_cpp_adapters/probe.cpp")
  target_link_libraries(QmtCppAdaptersProbe PRIVATE QmtHistoryLoader ${CMAKE_DL_LIBS})
  add_dependencies(QmtCppAdaptersProbe ParserQMT TraderQMT)
  add_test(NAME qmt_cpp_adapters_offline COMMAND QmtCppAdaptersProbe
    "$<TARGET_FILE:ParserQMT>" "$<TARGET_FILE:TraderQMT>")
endif()
