cmake_minimum_required(VERSION 3.24)
project(opus_worker_cancel LANGUAGES CXX)

find_package(Python 3.14 EXACT REQUIRED COMPONENTS Interpreter Development.Module)
set(PYBIND11_FINDPYTHON ON)
find_package(pybind11 2.13.6 EXACT CONFIG REQUIRED)
set(OPUS_OCCT_WHEEL_SDK "" CACHE PATH "OCCT 8.0.1 wheel SDK")
set(OPUS_OCCT_SOURCE "" CACHE PATH "Pinned OCCT 8.0.1 BRepCheck directory")
if(NOT MSVC OR NOT EXISTS "${OPUS_OCCT_WHEEL_SDK}/include/Standard_Version.hxx")
    message(FATAL_ERROR "Use the MSVC OCCT SDK for the matching OCP build")
endif()

set(guard "${CMAKE_CURRENT_SOURCE_DIR}/../rust_e6/prepare_validation.py")
set(derived "${CMAKE_CURRENT_BINARY_DIR}/validation")
set(properties_guard "${CMAKE_CURRENT_SOURCE_DIR}/prepare_properties.py")
get_filename_component(occt_top_algo "${OPUS_OCCT_SOURCE}" DIRECTORY)
set(properties "${CMAKE_CURRENT_BINARY_DIR}/properties")
execute_process(COMMAND "${Python_EXECUTABLE}" -B "${guard}" "${OPUS_OCCT_SOURCE}" "${OPUS_OCCT_WHEEL_SDK}" "${derived}"
    COMMAND_ERROR_IS_FATAL ANY)
execute_process(COMMAND "${Python_EXECUTABLE}" -B "${properties_guard}" "${occt_top_algo}" "${properties}"
    COMMAND_ERROR_IS_FATAL ANY)
add_custom_target(opus_cancel_source_guard
    COMMAND "${Python_EXECUTABLE}" -B "${guard}" "${OPUS_OCCT_SOURCE}" "${OPUS_OCCT_WHEEL_SDK}" "${derived}" --check
    COMMAND "${Python_EXECUTABLE}" -B "${properties_guard}" "${occt_top_algo}" "${properties}" --check
    VERBATIM)
pybind11_add_module(_opus_cancellable_validation MODULE NO_EXTRAS worker_bridge.cpp
    "${derived}/OpusE6Analyzer.cxx" "${derived}/OpusE6Face.cxx"
    "${properties}/OpusBRepBndLib.cxx" "${properties}/OpusBRepGProp.cxx")
add_dependencies(_opus_cancellable_validation opus_cancel_source_guard)
target_compile_features(_opus_cancellable_validation PRIVATE cxx_std_20)
target_include_directories(_opus_cancellable_validation SYSTEM PRIVATE "${OPUS_OCCT_WHEEL_SDK}/include")
target_include_directories(_opus_cancellable_validation PRIVATE "${derived}" "${properties}")
foreach(toolkit TKernel TKMath TKG2d TKG3d TKGeomBase TKBRep TKGeomAlgo TKTopAlgo TKPrim TKBO TKBool)
    target_link_libraries(_opus_cancellable_validation PRIVATE "${OPUS_OCCT_WHEEL_SDK}/lib/${toolkit}.lib")
endforeach()
install(TARGETS _opus_cancellable_validation DESTINATION .)
