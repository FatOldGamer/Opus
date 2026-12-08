#pragma once

#include "allocator_probe.hpp"

#ifdef _WIN32
#ifndef NOMINMAX
#define NOMINMAX
#endif
#include <windows.h>
#include <psapi.h>

#include <iomanip>
#include <iostream>
#include <limits>

namespace opus_allocator_memory {

struct Snapshot {
    std::size_t working_set;
    std::size_t peak_working_set;
    std::size_t private_commit;
    std::size_t peak_commit;

    void json() const {
        std::cout << "{\"working_set_bytes\": " << working_set
                  << ", \"peak_working_set_bytes\": " << peak_working_set
                  << ", \"private_commit_bytes\": " << private_commit
                  << ", \"peak_commit_bytes\": " << peak_commit << '}';
    }
};

inline Snapshot snapshot() {
    PROCESS_MEMORY_COUNTERS_EX counters{};
    counters.cb = sizeof(counters);
    if (!K32GetProcessMemoryInfo(GetCurrentProcess(), reinterpret_cast<PROCESS_MEMORY_COUNTERS*>(&counters),
                                 sizeof(counters))) {
        throw std::runtime_error("Cannot observe working set and private commit");
    }
    return {counters.WorkingSetSize, counters.PeakWorkingSetSize, counters.PrivateUsage, counters.PeakPagefileUsage};
}

inline void settings_json() {
#if defined(OPUS_MIMALLOC_REDIRECT)
    std::cout << "{\"purge_delay_ms\": " << mi_option_get(mi_option_purge_delay)
              << ", \"arena_eager_commit\": " << mi_option_get(mi_option_arena_eager_commit)
              << ", \"arena_reserve_bytes\": " << mi_option_get_size(mi_option_arena_reserve)
              << ", \"page_commit_on_demand\": " << mi_option_get(mi_option_page_commit_on_demand) << '}';
#else
    std::cout << "null";
#endif
}

inline void wait_for(std::string_view expected) {
    std::string command;
    if (!std::getline(std::cin, command) || command != expected) {
        throw std::runtime_error("Unexpected memory-trial command");
    }
}

template <typename Build, typename Verify, typename Describe>
int run(int argc, char** argv, Build build, Verify verify, Describe describe) {
    const auto entry = snapshot();
    const auto allocation = opus_allocator_probe::inspect();
    const auto probed = snapshot();
    if (argc != 4) {
        throw std::runtime_error("Usage: opus_native_threads --allocator-memory <batches> <workers>");
    }
    const int batches = std::stoi(argv[2]), workers = std::stoi(argv[3]);
    if (batches < 2 || batches > 64 || !(workers == 1 || workers == 2 || workers == 4 || workers == 8)) {
        throw std::runtime_error("Use 2–64 batches and 1, 2, 4 or 8 workers in the memory trial");
    }
    std::cout << "{\"phase\": \"ready\", \"entry\": ";
    entry.json();
    std::cout << ", \"after_allocator_probe\": ";
    probed.json();
    std::cout << ", \"allocator\": " << allocation.json() << ", \"settings\": ";
    settings_json();
    std::cout << "}\n" << std::flush;
    wait_for("run");
    {
        const auto bodies = build(workers);
        for (int sample = 1; sample < batches; ++sample) {
            verify(build(workers), bodies);
        }
        const auto live = snapshot();
        std::cout << "{\"phase\": \"live\", \"memory\": ";
        live.json();
        std::cout << ", \"geometry\": " << std::setprecision(std::numeric_limits<double>::max_digits10);
        describe(bodies);
        std::cout << "}\n" << std::flush;
        wait_for("release");
    }
    const auto released = snapshot();
    std::cout << "{\"phase\": \"released\", \"memory\": ";
    released.json();
    std::cout << "}\n" << std::flush;
    wait_for("done");
    return 0;
}

} // namespace opus_allocator_memory
#endif
