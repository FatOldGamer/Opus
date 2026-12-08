cmake_minimum_required(VERSION 3.24)
project(opus_native_thread_diagnosis LANGUAGES CXX)

find_package(Threads REQUIRED)
set(occt_toolkits TKernel TKMath TKG2d TKG3d TKGeomBase TKBRep
    TKGeomAlgo TKTopAlgo TKPrim TKBO TKBool TKFillet)
set(OPUS_OCCT_WHEEL_SDK "" CACHE PATH "OCCT headers and MSVC import libraries for the installed OCP wheel")
if(OPUS_OCCT_WHEEL_SDK)
    if(NOT MSVC)
        message(FATAL_ERROR "The wheel SDK uses Windows MSVC import libraries")
    endif()
    set(occt_include "${OPUS_OCCT_WHEEL_SDK}/include")
    if(NOT EXISTS "${occt_include}/Standard_Version.hxx")
        message(FATAL_ERROR "Generate the OCCT versioned headers in the wheel SDK first")
    endif()
    foreach(toolkit IN LISTS occt_toolkits)
        set(import_library "${OPUS_OCCT_WHEEL_SDK}/lib/${toolkit}.lib")
        if(NOT EXISTS "${import_library}")
            message(FATAL_ERROR "Wheel import library missing: ${import_library}")
        endif()
        list(APPEND occt_libraries "${import_library}")
    endforeach()
else()
    find_package(OpenCASCADE 8.0.1 EXACT CONFIG REQUIRED
        COMPONENTS FoundationClasses ModelingData ModelingAlgorithms)
    set(occt_include "${OpenCASCADE_INCLUDE_DIR}")
    set(occt_libraries ${occt_toolkits})
endif()

add_executable(opus_native_threads main.cpp)
target_compile_features(opus_native_threads PRIVATE cxx_std_20)
target_include_directories(opus_native_threads SYSTEM PRIVATE "${occt_include}")

set(OPUS_MIMALLOC_SOURCE "" CACHE PATH "Workspace-local mimalloc v3.6.1 source for the native allocator A/B")
if(OPUS_MIMALLOC_SOURCE)
    if(NOT MSVC OR NOT CMAKE_SIZEOF_VOID_P EQUAL 8 OR NOT OPUS_OCCT_WHEEL_SDK)
        message(FATAL_ERROR "The allocator A/B requires x64 MSVC and the OCCT wheel SDK")
    endif()
    file(STRINGS "${OPUS_MIMALLOC_SOURCE}/include/mimalloc.h" mimalloc_version
        REGEX "^#define MI_MALLOC_VERSION 30601[ \t]")
    if(NOT mimalloc_version OR NOT EXISTS "${OPUS_MIMALLOC_SOURCE}/bin/mimalloc-redirect.dll")
        message(FATAL_ERROR "Choose the official mimalloc v3.6.1 source directory with x64 redirect DLL")
    endif()
    set(MI_BUILD_SHARED ON CACHE BOOL "" FORCE)
    set(MI_BUILD_STATIC OFF CACHE BOOL "" FORCE)
    set(MI_BUILD_OBJECT OFF CACHE BOOL "" FORCE)
    set(MI_BUILD_TESTS OFF CACHE BOOL "" FORCE)
    set(MI_OVERRIDE ON CACHE BOOL "" FORCE)
    set(MI_WIN_REDIRECT ON CACHE BOOL "" FORCE)
    add_subdirectory("${OPUS_MIMALLOC_SOURCE}" "${CMAKE_CURRENT_BINARY_DIR}/mimalloc" EXCLUDE_FROM_ALL)
    set_property(TARGET opus_native_threads mimalloc PROPERTY MSVC_RUNTIME_LIBRARY "MultiThreadedDLL")
    target_compile_definitions(opus_native_threads PRIVATE OPUS_MIMALLOC_REDIRECT=1 MI_SHARED_LIB)
    # Keep mimalloc first in the link list so the dynamic CRT is redirected
    # before the OCCT wheel DLLs perform static allocations.
    target_link_libraries(opus_native_threads PRIVATE mimalloc)
    add_custom_command(TARGET opus_native_threads POST_BUILD
        COMMAND "${CMAKE_COMMAND}" -E copy_if_different
            "$<TARGET_FILE:mimalloc>"
            "${OPUS_MIMALLOC_SOURCE}/bin/mimalloc-redirect.dll"
            "$<TARGET_FILE_DIR:opus_native_threads>"
        VERBATIM)
endif()

target_link_libraries(opus_native_threads PRIVATE Threads::Threads ${occt_libraries})
if(WIN32)
    target_link_libraries(opus_native_threads PRIVATE bcrypt)
endif()
