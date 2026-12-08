#pragma once

#include <Standard.hxx>

#include <cstdlib>
#include <new>
#include <optional>
#include <sstream>
#include <stdexcept>
#include <string>
#include <string_view>

#if defined(OPUS_MIMALLOC_REDIRECT)
#include <mimalloc.h>
#endif

namespace opus_allocator_probe {

struct Evidence {
    const char* name;
    int occt_allocator_type;
    std::optional<int> mimalloc_version;
    std::optional<bool> requested_redirect;
    std::optional<bool> redirected;
    std::optional<bool> occt_allocation_in_mimalloc_heap;

    std::string json() const {
        auto boolean = [](std::optional<bool> value) {
            return !value ? "null" : (*value ? "true" : "false");
        };
        std::ostringstream result;
        result << "{\"name\": \"" << name << "\", \"occt_allocator_type\": " << occt_allocator_type
               << ", \"mimalloc_version\": "
               << (mimalloc_version ? std::to_string(*mimalloc_version) : "null")
               << ", \"requested_redirect\": " << boolean(requested_redirect)
               << ", \"redirected\": " << boolean(redirected)
               << ", \"occt_allocation_in_mimalloc_heap\": " << boolean(occt_allocation_in_mimalloc_heap)
               << '}';
        return result.str();
    }
};

inline Evidence inspect() {
    // Trigger OCCT's allocator initialization before reading its backend enum.
    auto* block = Standard::Allocate(64);
    auto type = Standard::GetAllocatorType();
#if defined(OPUS_MIMALLOC_REDIRECT)
    auto allocated_in_mimalloc = mi_is_in_heap_region(block);
#endif
    Standard::Free(block);

#if defined(OPUS_MIMALLOC_REDIRECT)
    const auto* setting = std::getenv("MIMALLOC_DISABLE_REDIRECT");
    std::string_view mode = setting ? setting : "0";
    if (mode != "0" && mode != "1") {
        throw std::runtime_error("Use MIMALLOC_DISABLE_REDIRECT=0 or =1 before starting the process");
    }
    bool requested = mode == "0";
    bool redirected = mi_is_redirected();
    auto* optimal = Standard::AllocateOptimal(4096);
    if (!optimal) {
        throw std::bad_alloc();
    }
    auto optimal_in_mimalloc = mi_is_in_heap_region(optimal);
    Standard::Free(optimal);

    auto* control = mi_malloc(64);
    bool control_ok = control && mi_is_in_heap_region(control);
    mi_free(control);
    if (!control_ok || type != Standard::AllocatorType::NATIVE || mi_version() != 30601
        || requested != redirected || requested != allocated_in_mimalloc || requested != optimal_in_mimalloc) {
        std::ostringstream problem;
        problem << std::boolalpha << "Allocator probe failed (requested=" << requested
                << ", redirected=" << redirected << ", Allocate=" << allocated_in_mimalloc
                << ", AllocateOptimal=" << optimal_in_mimalloc << ", mimalloc control=" << control_ok
                << ", OCCT allocator=" << static_cast<int>(type) << ", mimalloc version=" << mi_version() << ')';
        throw std::runtime_error(problem.str());
    }
    return {redirected ? "mimalloc" : "ucrt", static_cast<int>(type), mi_version(), requested,
            redirected, allocated_in_mimalloc};
#else
    const char* name = "unknown";
    switch (type) {
        case Standard::AllocatorType::NATIVE: name = "ucrt"; break;
        case Standard::AllocatorType::OPT: name = "occt_optimized"; break;
        case Standard::AllocatorType::TBB: name = "tbb"; break;
        case Standard::AllocatorType::JEMALLOC: name = "jemalloc"; break;
    }
    return {name, static_cast<int>(type), {}, {}, {}, {}};
#endif
}

inline std::string process_memory_json() {
#if defined(OPUS_MIMALLOC_REDIRECT)
    std::size_t peak_rss = 0, peak_commit = 0;
    mi_process_info(nullptr, nullptr, nullptr, nullptr, &peak_rss, nullptr, &peak_commit, nullptr);
    return "{\"peak_rss_bytes\": " + std::to_string(peak_rss)
         + ", \"peak_commit_bytes\": " + std::to_string(peak_commit) + '}';
#else
    return "{\"peak_rss_bytes\": null, \"peak_commit_bytes\": null}";
#endif
}

} // namespace opus_allocator_probe
