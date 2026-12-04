# 在构建目录复用已批准的 CORE-010。源码树和缺省 WtDataStorage 不参与覆盖。
find_package(Git REQUIRED)
get_filename_component(_root "${wt}/.." ABSOLUTE)
set(_lock "${_root}/config/native-reader-sources.json")
file(READ "${_lock}" _manifest)
string(JSON _patch_name GET "${_manifest}" wlc source)
string(JSON _expected GET "${_manifest}" wlc sha256)
set(_patch "${_root}/${_patch_name}")
set_property(DIRECTORY APPEND PROPERTY CMAKE_CONFIGURE_DEPENDS "${_lock}" "${_patch}")
file(SHA256 "${_patch}" _digest)
if(NOT _digest STREQUAL _expected)
  message(FATAL_ERROR "CORE-010 Writer lifecycle patch differs from the approved manifest")
endif()
set(_stage "${CMAKE_CURRENT_BINARY_DIR}/qmt-writer-lifecycle")
foreach(_file WtDataWriter.cpp WtDataWriter.h)
  configure_file("${wt}/WtDataStorage/${_file}" "${_stage}/src/WtDataStorage/${_file}" COPYONLY)
endforeach()
# Windows 的 Git 检出可将旧 Writer 混合换行转换为全 CRLF。
execute_process(COMMAND "${CMAKE_COMMAND}" -E env "GIT_CEILING_DIRECTORIES=${CMAKE_CURRENT_BINARY_DIR}"
  "${GIT_EXECUTABLE}" -C "${_stage}" apply --no-index --ignore-space-change --whitespace=nowarn "${_patch}"
  COMMAND_ERROR_IS_FATAL ANY)
add_library(WtDataStorageLifecycle SHARED
  "${_stage}/src/WtDataStorage/WtDataWriter.cpp" "${wt}/WtDataStorage/WtDataReader.cpp"
  "${wt}/WtDataStorage/WtBtDtReader.cpp" "${wt}/WtDataStorage/WtRdmDtReader.cpp")
target_include_directories(WtDataStorageLifecycle PRIVATE "${wt}/WtDataStorage" ${INCS})
target_link_libraries(WtDataStorageLifecycle PRIVATE WTSUtils Boost::filesystem Boost::thread)
