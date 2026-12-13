#include "worker.h"
#if defined(_WIN32)
#include <windows.h>
// In the stock headers Standard_EXPORT is empty for consumers. With MSVC
// taking that function's address would give the executable's import thunk.
// Request dllimport in this translation unit to get TKernel's real address.
#define Standard_EXPORT __declspec(dllimport)
#define Standard_EXPORTEXTERN extern __declspec(dllimport)
#define Standard_EXPORTEXTERNC extern "C" __declspec(dllimport)
#include <NCollection_BaseAllocator.hxx>
#endif

namespace {
const OpusWorkerApiV1* resolve() noexcept {
#if defined(_WIN32)
    // Resolve only in the actual linked TKernel. Never load a second OCCT runtime.
    HMODULE linked = nullptr;
    if (GetModuleHandleExA(GET_MODULE_HANDLE_EX_FLAG_FROM_ADDRESS |
                           GET_MODULE_HANDLE_EX_FLAG_UNCHANGED_REFCOUNT,
                           reinterpret_cast<LPCSTR>(&NCollection_BaseAllocator::CommonBaseAllocator),
                           &linked)) {
        using Query = const OpusWorkerApiV1* (*)();
        auto query = reinterpret_cast<Query>(GetProcAddress(linked, "opus_occt_worker_api_v1"));
        if (query) return query();
    }
#endif
    return nullptr;
}
const OpusWorkerApiV1* api() noexcept {
    static const auto* const instance = resolve();
    return instance;
}
}

int opus_worker_enter() {
    return api() ? api()->enter() : 1;
}
void opus_worker_leave() {
    if (api()) api()->leave();
}
int opus_worker_stats(OpusWorkerStats* out) {
    if (!out) return 2;
    *out = {};
    if (!api()) return 1;
    api()->stats(out);
    return 0;
}
