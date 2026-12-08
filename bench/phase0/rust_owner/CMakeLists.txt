cmake_minimum_required(VERSION 3.24)
project(opus_owner_kernel LANGUAGES CXX)

set(OPUS_OCCT_WHEEL_SDK "" CACHE PATH "Headers and import libraries used by the Opus OCP wheel")
if(NOT MSVC OR NOT EXISTS "${OPUS_OCCT_WHEEL_SDK}/include/Standard_Version.hxx")
    message(FATAL_ERROR "Provide the x64 MSVC OCCT wheel SDK")
endif()

add_library(opus_owner_kernel SHARED kernel.cpp)
target_compile_features(opus_owner_kernel PRIVATE cxx_std_20)
target_include_directories(opus_owner_kernel SYSTEM PRIVATE "${OPUS_OCCT_WHEEL_SDK}/include")
foreach(toolkit TKernel TKMath TKGeomBase TKBRep TKTopAlgo TKPrim)
    target_link_libraries(opus_owner_kernel PRIVATE "${OPUS_OCCT_WHEEL_SDK}/lib/${toolkit}.lib")
endforeach()
