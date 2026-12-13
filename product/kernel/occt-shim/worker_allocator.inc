// Compiled into Opus's private build of TKernel 8.0.1, in the translation
// unit of NCollection_BaseAllocator. Keep the upstream singleton outside a
// registered worker, including during loader initialization and shutdown.
#include "worker.h"
#include <atomic>
#include <new>
namespace {
using Holder = occ::handle<NCollection_BaseAllocator>;
std::atomic<uint64_t> created{0}, released{0}, destroyed{0};

class alignas(64) WorkerAllocator final : public NCollection_BaseAllocator {
  public:
    // The inherited OCCT new/delete pair does not promise over-alignment.
    static void *operator new(size_t bytes) {
        return ::operator new(bytes, std::align_val_t{alignof(WorkerAllocator)});
    }
    static void operator delete(void *p) noexcept {
        ::operator delete(p, std::align_val_t{alignof(WorkerAllocator)});
    }
    uint64_t id = 1 + created.fetch_add(1, std::memory_order_relaxed);
    ~WorkerAllocator() override { destroyed.fetch_add(1, std::memory_order_relaxed); }
};
static_assert(alignof(WorkerAllocator) >= 64 && sizeof(WorkerAllocator) % 64 == 0);

// No owning TLS destructor under the Windows loader lock. The Rust guard
// explicitly releases this reference after the lane-local state has dropped.
// Collections can keep their own intrusive references beyond that point.
thread_local Holder *localOwner = nullptr;

int enterWorker() noexcept {
    if (localOwner)
        return 2;
    try {
        Holder object(new WorkerAllocator);
        if (reinterpret_cast<uintptr_t>(object.get()) % 64 != 0)
            return 2;
        localOwner = new Holder(object);
        return 0;
    } catch (const std::bad_alloc &) {
        return 3;
    } catch (...) {
        return 2;
    }
}
void leaveWorker() noexcept {
    auto owner = localOwner;
    if (!owner)
        return;
    localOwner = nullptr;
    delete owner;
    released.fetch_add(1, std::memory_order_relaxed);
}
void workerStats(OpusWorkerStats *out) noexcept {
    *out = {created.load(), released.load(), destroyed.load(),
            localOwner ? static_cast<WorkerAllocator *>(localOwner->get())->id : 0};
}
} // namespace
extern "C" __declspec(dllexport) const OpusWorkerApiV1 *opus_occt_worker_api_v1() noexcept {
    static const OpusWorkerApiV1 table{enterWorker, leaveWorker, workerStats};
    return &table;
}
