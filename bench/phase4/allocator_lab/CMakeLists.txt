cmake_minimum_required(VERSION 3.24)
project(opus_allocator_lab LANGUAGES CXX)

find_package(Python 3.14 EXACT REQUIRED COMPONENTS Development.Embed)
set(OPUS_OCCT_WHEEL_SDK "" CACHE PATH "OCCT headers and OCP wheel import libraries")
set(OPUS_MIMALLOC_SOURCE "" CACHE PATH "mimalloc 3.6.1 source used for the allocator diagnostic")
set(OPUS_MIMALLOC_BUILD "" CACHE PATH "mimalloc build directory of the existing allocator diagnostic")
if(NOT MSVC OR NOT EXISTS "${OPUS_MIMALLOC_BUILD}/mimalloc/mimalloc.dll.lib")
    message(FATAL_ERROR "Build the Windows mimalloc diagnostic first")
endif()

add_executable(opus_allocator_python launcher.cpp)
target_compile_features(opus_allocator_python PRIVATE cxx_std_20)
set_property(TARGET opus_allocator_python PROPERTY MSVC_RUNTIME_LIBRARY "MultiThreadedDLL")
target_compile_definitions(opus_allocator_python PRIVATE OPUS_MIMALLOC_REDIRECT=1 MI_SHARED_LIB)
target_include_directories(opus_allocator_python SYSTEM PRIVATE
    "${OPUS_OCCT_WHEEL_SDK}/include" "${OPUS_MIMALLOC_SOURCE}/include")
target_link_libraries(opus_allocator_python PRIVATE "${OPUS_MIMALLOC_BUILD}/mimalloc/mimalloc.dll.lib"
    Python::Python "${OPUS_OCCT_WHEEL_SDK}/lib/TKernel.lib")
add_custom_command(TARGET opus_allocator_python POST_BUILD
    COMMAND "${CMAKE_COMMAND}" -E copy_if_different "${OPUS_MIMALLOC_BUILD}/mimalloc.dll"
    "${OPUS_MIMALLOC_BUILD}/mimalloc-redirect.dll" "$<TARGET_FILE_DIR:opus_allocator_python>"
    VERBATIM)

add_executable(opus_compute_python profile_launcher.cpp)
target_compile_features(opus_compute_python PRIVATE cxx_std_20)
set_property(TARGET opus_compute_python PROPERTY MSVC_RUNTIME_LIBRARY "MultiThreadedDLL")
target_compile_definitions(opus_compute_python PRIVATE OPUS_MIMALLOC_REDIRECT=1 MI_SHARED_LIB)
target_include_directories(opus_compute_python SYSTEM PRIVATE
    "${OPUS_OCCT_WHEEL_SDK}/include" "${OPUS_MIMALLOC_SOURCE}/include")
target_link_libraries(opus_compute_python PRIVATE "${OPUS_MIMALLOC_BUILD}/mimalloc/mimalloc.dll.lib"
    Python::Python "${OPUS_OCCT_WHEEL_SDK}/lib/TKernel.lib")
add_custom_command(TARGET opus_compute_python POST_BUILD
    COMMAND "${CMAKE_COMMAND}" -E copy_if_different "${OPUS_MIMALLOC_BUILD}/mimalloc.dll"
    "${OPUS_MIMALLOC_BUILD}/mimalloc-redirect.dll" "$<TARGET_FILE_DIR:opus_compute_python>"
    VERBATIM)
