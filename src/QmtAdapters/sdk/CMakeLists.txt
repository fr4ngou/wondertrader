cmake_minimum_required(VERSION 3.24)
find_package(Protobuf CONFIG QUIET)
if(NOT Protobuf_FOUND)
  find_package(Protobuf MODULE REQUIRED)
endif()
find_package(gRPC CONFIG REQUIRED)
get_filename_component(qmt_proto_root "${CMAKE_CURRENT_SOURCE_DIR}/../../../proto" ABSOLUTE)
set(qmt_generated "${CMAKE_CURRENT_BINARY_DIR}/generated")
file(MAKE_DIRECTORY "${qmt_generated}")
set(qmt_schemas accounts common history market orders reference reports)
foreach(schema IN LISTS qmt_schemas)
  list(APPEND qmt_inputs "${qmt_proto_root}/qmt/proxy/v1/${schema}.proto")
  foreach(suffix IN ITEMS pb.cc pb.h grpc.pb.cc grpc.pb.h)
    list(APPEND qmt_outputs "${qmt_generated}/qmt/proxy/v1/${schema}.${suffix}")
  endforeach()
endforeach()
# 部分 Protobuf 配置只导出 target，标准类型的 .proto 位于安装 include 目录。
find_path(qmt_well_known google/protobuf/empty.proto REQUIRED)
add_custom_command(OUTPUT ${qmt_outputs}
  COMMAND protobuf::protoc --proto_path=${qmt_proto_root} --proto_path=${qmt_well_known}
    --cpp_out=dllexport_decl=QMT_SDK_API:${qmt_generated}
    --grpc_out=${qmt_generated}
    --plugin=protoc-gen-grpc=$<TARGET_FILE:gRPC::grpc_cpp_plugin> ${qmt_inputs}
  DEPENDS ${qmt_inputs} protobuf::protoc gRPC::grpc_cpp_plugin VERBATIM)
# 一个 WT 进程可同时加载多个插件，所有生成消息只能注册在同一个动态库中。
add_library(QmtProxySdk SHARED Connection.cpp ${qmt_outputs})
set_target_properties(QmtProxySdk PROPERTIES POSITION_INDEPENDENT_CODE YES WINDOWS_EXPORT_ALL_SYMBOLS YES)
target_compile_features(QmtProxySdk PUBLIC cxx_std_17)
target_include_directories(QmtProxySdk PUBLIC "${qmt_generated}" "${CMAKE_CURRENT_SOURCE_DIR}")
target_link_libraries(QmtProxySdk PUBLIC protobuf::libprotobuf gRPC::grpc++)

target_compile_definitions(QmtProxySdk PRIVATE QMT_PROXY_SDK_BUILD)
# Protobuf 消息及默认实例显式导入导出；gRPC 生成的服务方法由 CMake 导出。
if(MSVC)
  target_compile_options(QmtProxySdk PUBLIC "/FI${CMAKE_CURRENT_SOURCE_DIR}/Export.h")
else()
  target_compile_options(QmtProxySdk PUBLIC "SHELL:-include '${CMAKE_CURRENT_SOURCE_DIR}/Export.h'")
endif()
