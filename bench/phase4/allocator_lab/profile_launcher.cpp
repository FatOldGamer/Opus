#define PY_SSIZE_T_CLEAN
#define NOMINMAX
#include <Python.h>
#include <windows.h>

#include "../../phase0/native_threads/allocator_probe.hpp"

#include <iostream>
#include <string>
#include <string_view>

int wmain(int argc, wchar_t** argv) {
    try {
        const auto* python = _wgetenv(L"OPUS_ALLOCATOR_BASE_PYTHON");
        const auto* job_name = _wgetenv(L"OPUS_ALLOCATOR_JOB");
        const auto* profile = _wgetenv(L"OPUS_ALLOCATOR_ACTIVE_PROFILE");
        if (!python || !job_name || !profile) {
            throw std::runtime_error("Opus allocator launcher requires planner settings");
        }
        std::wstring program(python);
        const std::wstring_view selected(profile);
        if (selected != L"snel" && selected != L"gebalanceerd") {
            throw std::runtime_error("Unknown Opus allocator profile");
        }
        HANDLE job = OpenJobObjectW(JOB_OBJECT_ASSIGN_PROCESS, FALSE, job_name);
        if (!job) {
            throw std::runtime_error("Unable to open the Opus commit limit");
        }
        const bool assigned = AssignProcessToJobObject(job, GetCurrentProcess()) != FALSE;
        CloseHandle(job);
        if (!assigned) {
            throw std::runtime_error("Unable to apply the Opus commit limit");
        }
        const auto evidence = opus_allocator_probe::inspect();
        const auto purge = mi_option_get(mi_option_purge_delay);
        if (!evidence.redirected.value_or(false) || !evidence.occt_allocation_in_mimalloc_heap.value_or(false)
            || purge != (selected == L"gebalanceerd" ? 0 : 1000)) {
            throw std::runtime_error("The requested Opus allocator was not activated");
        }
        const auto receipt = evidence.json();
        if (_putenv_s("OPUS_ALLOCATOR_PROCESS_PROOF", receipt.c_str()) != 0) {
            throw std::runtime_error("Unable to report the verified OCCT allocator");
        }
        if (_wputenv_s(L"__PYVENV_LAUNCHER__", program.c_str()) != 0) {
            throw std::runtime_error("Unable to select the original Python environment");
        }
        argv[0] = program.data();
        return Py_Main(argc, argv);
    } catch (const std::exception& error) {
        std::cerr << error.what() << '\n';
        return 2;
    }
}
