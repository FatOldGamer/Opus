cmake_minimum_required(VERSION 3.24)
project(opus_reference_spike_shim LANGUAGES CXX)

set(OPUS_OCCT_WHEEL_SDK "" CACHE PATH "Headers and import libraries used by the Opus OCP wheel")
set(OPUS_RUST_IMPORT_LIBRARY "" CACHE FILEPATH "Cargo's opus_reference_ffi.dll.lib")
if(NOT MSVC OR NOT EXISTS "${OPUS_OCCT_WHEEL_SDK}/include/Standard_Version.hxx"
        OR NOT EXISTS "${OPUS_RUST_IMPORT_LIBRARY}")
    message(FATAL_ERROR "Provide the x64 MSVC OCCT wheel SDK and the compiled Rust import library")
endif()

add_library(opus_reference_shim SHARED shim.cpp)
target_compile_features(opus_reference_shim PRIVATE cxx_std_20)
target_include_directories(opus_reference_shim SYSTEM PRIVATE "${OPUS_OCCT_WHEEL_SDK}/include")
target_link_libraries(opus_reference_shim PRIVATE "${OPUS_RUST_IMPORT_LIBRARY}"
    "${OPUS_OCCT_WHEEL_SDK}/lib/TKernel.lib"
    "${OPUS_OCCT_WHEEL_SDK}/lib/TKBRep.lib"
    "${OPUS_OCCT_WHEEL_SDK}/lib/TKTopAlgo.lib")
