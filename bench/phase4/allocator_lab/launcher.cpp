#define PY_SSIZE_T_CLEAN
#include <Python.h>
#include "../../phase0/native_threads/allocator_probe.hpp"

#ifndef NOMINMAX
#define NOMINMAX
#endif
#include <windows.h>

#include <filesystem>
#include <fstream>
#include <iostream>

int wmain(int argc, wchar_t** argv) {
    try {
        const auto evidence = opus_allocator_probe::inspect();
        const auto* python = _wgetenv(L"OPUS_ALLOCATOR_BASE_PYTHON");
        const auto* receipts = _wgetenv(L"OPUS_ALLOCATOR_RECEIPTS");
        const auto* role = std::getenv("OPUS_ALLOCATOR_ROLE");
        if (!python || !receipts || !role) {
            throw std::runtime_error("Run the allocator launcher through the registered experiment");
        }
        const auto pid = GetCurrentProcessId();
        {
            auto path = std::filesystem::path(receipts) / (std::to_wstring(pid) + L".json");
            std::ofstream receipt(path, std::ios::binary);
            receipt << "{\"pid\":" << pid << ",\"role\":\"" << role << "\",\"allocator\":" << evidence.json()
                    << ",\"purge_delay_ms\":" << mi_option_get(mi_option_purge_delay)
                    << ",\"arena_reservation_bytes\":" << mi_option_get_size(mi_option_arena_reserve) << "}";
            if (!receipt) {
                throw std::runtime_error("Could not write process allocator evidence");
            }
        }
        // Retain the normal virtual environment and its standard library paths.
        std::wstring program(python);
        if (_wputenv_s(L"__PYVENV_LAUNCHER__", program.c_str()) != 0) {
            throw std::runtime_error("Could not select the original Python virtual environment");
        }
        argv[0] = program.data();
        return Py_Main(argc, argv);
    } catch (const std::exception& error) {
        std::cerr << error.what() << '\n';
        return 2;
    }
}
