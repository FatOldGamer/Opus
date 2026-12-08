cmake_minimum_required(VERSION 3.24)
project(opus_occt_iterator LANGUAGES CXX)

find_package(Python 3.14 EXACT REQUIRED COMPONENTS Interpreter Development.Module)
set(PYBIND11_FINDPYTHON ON)
find_package(pybind11 2.13.6 EXACT CONFIG REQUIRED)
if(NOT MSVC)
    message(FATAL_ERROR "Use the same MSVC runtime as the Opus OCP wheel")
endif()

pybind11_add_module(_opus_occt_iterator_runtime MODULE NO_EXTRAS iterator_runtime.cpp)
target_compile_features(_opus_occt_iterator_runtime PRIVATE cxx_std_20)
install(TARGETS _opus_occt_iterator_runtime RUNTIME DESTINATION . LIBRARY DESTINATION .)

pybind11_add_module(_opus_occt_iterator_late_b7 MODULE NO_EXTRAS late_extension.cpp)
target_compile_features(_opus_occt_iterator_late_b7 PRIVATE cxx_std_20)
