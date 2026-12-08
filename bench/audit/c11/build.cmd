@echo off
@call "C:\Program Files (x86)\Microsoft Visual Studio\18\BuildTools\VC\Auxiliary\Build\vcvars64.bat" >nul
@if errorlevel 1 exit /b 1
@set "DRAFT_C11_CMAKE=C:\Program Files (x86)\Microsoft Visual Studio\18\BuildTools\Common7\IDE\CommonExtensions\Microsoft\CMake\CMake\bin\cmake.exe"
@set "DRAFT_C11_NINJA=C:\Program Files (x86)\Microsoft Visual Studio\18\BuildTools\Common7\IDE\CommonExtensions\Microsoft\CMake\Ninja\ninja.exe"
@"%DRAFT_C11_CMAKE%" -S .cache/c11-next/src -B .cache/c11-next/build -G Ninja -DCMAKE_BUILD_TYPE=Release -DCMAKE_TRY_COMPILE_CONFIGURATION=Release "-DCMAKE_MAKE_PROGRAM=%DRAFT_C11_NINJA%" "-DOPUS_OCCT_WHEEL_SDK=%CD%\.cache\occt-sdk" "-DOPUS_MIMALLOC_SOURCE=%CD%\.cache\mimalloc-source\mimalloc-3.6.1"
@if errorlevel 1 exit /b 1
@"%DRAFT_C11_CMAKE%" --build .cache/c11-next/build --target opus_native_threads
