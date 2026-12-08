#pragma once

#include <cstring>

namespace e7_memory {
constexpr std::size_t capacity = 4096;
constexpr std::uintptr_t no_match = 0;
enum class Kind { private_other, heap_segment, worker_stack, image_or_mapping };

struct Allocation {
    std::uintptr_t base = 0;
    std::uint64_t committed = 0;
    Kind kind = Kind::private_other;
};

struct Snapshot {
    std::array<Allocation, capacity> allocations{};
    std::size_t count = 0;
    std::uint64_t heap_regions = 0;
    std::uint64_t heap_walk_status = 0, vm_status = 0;
};

struct StackRange {
    std::uintptr_t bottom = 0;
    std::uintptr_t top = 0;
};

// Workers register only at startup. The recorder reads these after the first
// wave has joined; this mutex also supports the owner registration.
inline std::mutex stack_guard;
inline std::array<StackRange, 32> stacks{};
inline std::size_t stack_count = 0;

inline void register_stack() {
    ULONG_PTR lower = 0, upper = 0;
    GetCurrentThreadStackLimits(&lower, &upper);
    std::lock_guard lock(stack_guard);
    if (stack_count < stacks.size()) stacks[stack_count++] = {lower, upper};
}

inline std::uintptr_t allocation_at(const void* address) {
    MEMORY_BASIC_INFORMATION information{};
    if (!VirtualQuery(address, &information, sizeof(information))) return no_match;
    return reinterpret_cast<std::uintptr_t>(information.AllocationBase);
}

inline void collect(Snapshot& snapshot) {
    snapshot.count = 0;
    snapshot.heap_regions = 0;
    snapshot.heap_walk_status = 0;
    snapshot.vm_status = 0;
    std::array<std::uintptr_t, 256> heap_bases{};
    auto heap = GetProcessHeap();
    if (HeapLock(heap)) {
        PROCESS_HEAP_ENTRY entry{};
        while (HeapWalk(heap, &entry)) {
            if (!(entry.wFlags & PROCESS_HEAP_REGION)) continue;
            if (snapshot.heap_regions == heap_bases.size()) {
                snapshot.heap_walk_status = ERROR_INSUFFICIENT_BUFFER;
                break;
            }
            const auto base = allocation_at(entry.lpData);
            if (!base) {
                snapshot.heap_walk_status = ERROR_INVALID_ADDRESS;
                break;
            }
            heap_bases[snapshot.heap_regions++] = base;
        }
        if (!snapshot.heap_walk_status && GetLastError() != ERROR_NO_MORE_ITEMS)
            snapshot.heap_walk_status = GetLastError();
        if (!HeapUnlock(heap) && !snapshot.heap_walk_status) snapshot.heap_walk_status = GetLastError();
    } else {
        snapshot.heap_walk_status = GetLastError();
    }

    SYSTEM_INFO host{};
    GetSystemInfo(&host);
    const auto end = reinterpret_cast<std::uintptr_t>(host.lpMaximumApplicationAddress);
    std::lock_guard lock(stack_guard);
    for (auto cursor = reinterpret_cast<std::uintptr_t>(host.lpMinimumApplicationAddress); cursor < end;) {
        MEMORY_BASIC_INFORMATION information{};
        if (!VirtualQuery(reinterpret_cast<const void*>(cursor), &information, sizeof(information))) {
            snapshot.vm_status = GetLastError();
            break;
        }
        auto start = reinterpret_cast<std::uintptr_t>(information.BaseAddress);
        auto next = start + information.RegionSize;
        if (next <= cursor) {
            snapshot.vm_status = ERROR_INVALID_ADDRESS;
            break;
        }
        cursor = next;
        if (information.State != MEM_COMMIT) continue;
        const auto base = reinterpret_cast<std::uintptr_t>(information.AllocationBase);
        if (snapshot.count && snapshot.allocations[snapshot.count - 1].base == base) {
            snapshot.allocations[snapshot.count - 1].committed += information.RegionSize;
            continue;
        }
        if (snapshot.count == snapshot.allocations.size()) {
            snapshot.vm_status = ERROR_INSUFFICIENT_BUFFER;
            break;
        }
        auto kind = Kind::image_or_mapping;
        if (information.Type == MEM_PRIVATE) {
            kind = Kind::private_other;
            if (std::find(heap_bases.begin(), heap_bases.begin() + snapshot.heap_regions, base)
                != heap_bases.begin() + snapshot.heap_regions) {
                kind = Kind::heap_segment;
            } else if (std::any_of(stacks.begin(), stacks.begin() + stack_count,
                                   [&](auto stack) { return base < stack.top && next > stack.bottom; })) {
                kind = Kind::worker_stack;
            }
        }
        snapshot.allocations[snapshot.count++] = {base, information.RegionSize, kind};
    }
}

inline Snapshot snapshots[2];
inline bool measured = false;
inline std::size_t cursor = 0;

inline void change(const Allocation& slot, std::int64_t amount, std::int64_t* out) {
    const auto kind = static_cast<std::size_t>(slot.kind);
    out[5 + kind] += amount;
    if (amount > 0) out[9 + kind] += amount;
}

inline void record(std::int64_t* out) {
    auto& current = snapshots[cursor];
    auto& previous = snapshots[1 - cursor];
    const auto begin = now();
    collect(current);
    out[0] = current.heap_regions;
    out[1] = current.count;
    out[2] = current.heap_walk_status;
    out[3] = current.vm_status;
    if (measured && !(previous.heap_walk_status || current.heap_walk_status
                     || previous.vm_status || current.vm_status)) {
        std::size_t i = 0, j = 0;
        while (i < previous.count || j < current.count) {
            if (j == current.count || (i < previous.count && previous.allocations[i].base < current.allocations[j].base)) {
                const auto& removed = previous.allocations[i++];
                change(removed, -static_cast<std::int64_t>(removed.committed), out);
            } else if (i == previous.count || current.allocations[j].base < previous.allocations[i].base) {
                const auto& added = current.allocations[j++];
                change(added, static_cast<std::int64_t>(added.committed), out);
            } else {
                const auto& before = previous.allocations[i++];
                const auto& after = current.allocations[j++];
                if (before.kind == after.kind) {
                    change(after, static_cast<std::int64_t>(after.committed) - static_cast<std::int64_t>(before.committed), out);
                } else {
                    change(before, -static_cast<std::int64_t>(before.committed), out);
                    change(after, static_cast<std::int64_t>(after.committed), out);
                }
            }
        }
        out[13] = 1;
    }
    out[4] = now() - begin;
    measured = true;
    cursor = 1 - cursor;
}

inline bool control(std::int64_t* out) {
    register_stack();
    std::int64_t prime[14]{};
    record(prime);
    auto heap = GetProcessHeap();
    std::array<void*, 128> allocations{};
    for (auto& item : allocations) {
        item = HeapAlloc(heap, 0, 64 * 1024);
        if (item) std::memset(item, 1, 64 * 1024);
    }
    record(out);
    auto* deliberate_non_heap = VirtualAlloc(nullptr, 8 * 1024 * 1024, MEM_COMMIT | MEM_RESERVE, PAGE_READWRITE);
    if (deliberate_non_heap) std::memset(deliberate_non_heap, 1, 8 * 1024 * 1024);
    record(out + 14);
    if (deliberate_non_heap) VirtualFree(deliberate_non_heap, 0, MEM_RELEASE);
    for (auto item : allocations) if (item) HeapFree(heap, 0, item);
    return deliberate_non_heap && std::all_of(allocations.begin(), allocations.end(), [](auto item) { return item != nullptr; });
}
} // namespace e7_memory
