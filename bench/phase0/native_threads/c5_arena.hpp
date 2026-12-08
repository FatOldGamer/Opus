#pragma once

#if defined(_WIN32) && defined(OPUS_MIMALLOC_REDIRECT)
#include <set>

namespace opus_c5_arena {

using opus_scale_probe::qpc;
constexpr std::size_t model_count = 56;

class Arena {
public:
    explicit Arena(std::size_t capacity) {
        if (mi_reserve_os_memory_ex(capacity, false, false, true, &id) != 0 || !id) {
            throw std::runtime_error("Failed to reserve an exclusive mimalloc arena");
        }
        base = reinterpret_cast<std::uintptr_t>(mi_arena_area(id, &size));
        heap = mi_heap_new_in_arena(id);
        if (!heap || !base || size < capacity) throw std::runtime_error("Invalid exclusive arena or arena heap");
    }
    ~Arena() { mi_heap_delete(heap); }
    Arena(const Arena&) = delete;
    Arena& operator=(const Arena&) = delete;

    bool owns(const void* ptr) const { return ptr && mi_arena_contains(id, ptr) && mi_heap_contains(heap, ptr); }

    mi_arena_id_t id{};
    mi_heap_t* heap{};
    std::uintptr_t base{};
    std::size_t size{};
};

struct Work {
    const std::vector<std::size_t>& order;
    const std::vector<std::size_t>& cpus;
    std::array<Candidate, model_count> bodies{};
    std::array<opus_scale_probe::Lane, 8> lanes{};
    std::array<std::exception_ptr, 8> errors{};
};

struct ArenaGroup {
    Work& work;
    const Arena& arena;
    std::size_t first_lane;

    void run_lane(std::size_t member) {
        auto lane = first_lane + member;
        auto cpu = work.cpus[lane];
        try {
            if (!SetThreadAffinityMask(GetCurrentThread(), opus_scale_probe::cpu_mask(cpu)) || GetCurrentProcessorNumber() != cpu) {
                throw std::runtime_error("Lost the assigned physical CPU in the exclusive arena");
            }
            struct Restore {
                mi_theap_t* old;
                ~Restore() { mi_theap_set_default(old); }
            } restore{mi_theap_set_default(mi_heap_theap(arena.heap))};
            auto* standard = Standard::Allocate(64);
            auto* optimal = Standard::AllocateOptimal(4096);
            bool proved = arena.owns(standard) && arena.owns(optimal);
            Standard::Free(standard);
            Standard::Free(optimal);
            if (!proved) throw std::runtime_error("An actual OCCT allocation did not use this group arena");
            auto began = qpc();
            auto cycles = opus_pool_probe::thread_cycles();
            for (std::size_t i = lane; i < model_count; i += work.lanes.size()) {
                work.bodies[i] = evaluate_candidate(work.order[i]);
            }
            work.lanes[lane] = {began, qpc(), opus_pool_probe::thread_cycles() - cycles, cpu};
            if (GetCurrentProcessorNumber() != cpu) throw std::runtime_error("CPU affinity changed during exact work");
        } catch (...) {
            work.errors[lane] = std::current_exception();
        }
    }
};

using LanePool = opus_pool_probe::PersistentPoolFor<ArenaGroup>;

struct Split {
    std::array<LanePool*, 2> pools;
    std::array<ArenaGroup*, 2> groups;

    void run_lane(std::size_t lane) { pools[lane]->execute(*groups[lane]); }
};

void verify(const Work& work, const opus_scale_probe::Baseline& baseline, const Arena& first, const Arena* second) {
    for (const auto& error : work.errors) if (error) std::rethrow_exception(error);
    for (std::size_t i = 0; i < work.order.size(); ++i) {
        const auto& expected = baseline[work.order[i]];
        const auto& candidate = work.bodies[i];
        const auto& arena = second && i % work.lanes.size() >= 4 ? *second : first;
        const auto& named = candidate.stages.back().stage.references;
        if (!arena.owns(candidate.shape.TShape().get()) || !arena.owns(named[0].TShape().get())
            || !arena.owns(named[1].TShape().get())) {
            throw std::runtime_error("A live OCCT body, face or edge is outside its exclusive arena");
        }
        if (candidate.witness != expected.candidate.witness || candidate.cut_history != expected.candidate.cut_history
            || candidate.fillet_history != expected.candidate.fillet_history || brep(candidate.shape) != expected.body
            || opus_pool_probe::reference_bytes(candidate) != expected.references) {
            throw std::runtime_error("The arena comparison changed geometry, references or lineage");
        }
    }
}

int run(int argc, char** argv) {
    if (argc != 12 || !mi_is_redirected()) throw std::runtime_error("Use --c5-arena dir one|split eight logical CPUs with mimalloc");
    std::string_view mode(argv[3]);
    if (mode != "one" && mode != "split") throw std::runtime_error("Invalid arena configuration");
    std::vector<std::size_t> cpus;
    for (int i = 4; i < argc; ++i) cpus.push_back(std::stoul(argv[i]));
    if (std::set<std::size_t>(cpus.begin(), cpus.end()).size() != 8) throw std::runtime_error("Use eight distinct physical cores");
    auto baseline = opus_scale_probe::compose_baseline(argv[2]);
    auto half_size = std::max<std::size_t>(128 * 1024 * 1024, mi_arena_min_size());
    Arena first(mode == "one" ? 2 * half_size : half_size);
    std::optional<Arena> second;
    std::optional<LanePool> unified, group0, group1;
    std::optional<opus_pool_probe::PersistentPoolFor<Split>> control;
    if (mode == "split") {
        second.emplace(half_size);
        if (first.id == second->id || first.size != second->size
            || (first.base < second->base ? second->base - first.base < first.size : first.base - second->base < second->size)) {
            throw std::runtime_error("The requested group arenas overlap or have different reservations");
        }
        group0.emplace(4);
        group1.emplace(4);
        control.emplace(2);
    } else {
        unified.emplace(8);
    }
    opus_publication_probe::ready(baseline);
    auto print_arena = [](const Arena& arena) {
        std::cout << "{\"id\":" << reinterpret_cast<std::uintptr_t>(arena.id) << ",\"base\":" << arena.base
                  << ",\"bytes\":" << arena.size << '}';
    };
    std::cout << "{\"arenas\":[";
    print_arena(first);
    if (second) { std::cout << ','; print_arena(*second); }
    std::cout << "]}" << std::endl;

    std::string line;
    while (std::getline(std::cin, line) && line != "stop") {
        std::istringstream input(line);
        std::vector<std::size_t> order;
        for (std::size_t i = 0; i < model_count; ++i) order.push_back(opus_scale_probe::read_width(input));
        Work work{order, cpus};
        ArenaGroup first_work{work, first, 0};
        auto started = qpc();
        if (second) {
            ArenaGroup second_work{work, *second, 4};
            Split arguments{{&*group0, &*group1}, {&first_work, &second_work}};
            control->execute(arguments);
        } else {
            unified->execute(first_work);
        }
        auto finished = qpc();
        verify(work, baseline, first, second ? &*second : nullptr);
        std::cout << "{\"start\":" << started << ",\"end\":" << finished << ",\"verified_bodies\":" << model_count << ",\"lanes\":[";
        for (std::size_t i = 0; i < work.lanes.size(); ++i) {
            const auto& lane = work.lanes[i];
            std::cout << (i ? "," : "") << "{\"core\":" << lane.cpu << ",\"start\":" << lane.begin << ",\"end\":" << lane.end
                      << ",\"cycles\":" << lane.cycles << ",\"arena\":"
                      << reinterpret_cast<std::uintptr_t>((second && i >= 4 ? *second : first).id) << '}';
        }
        std::cout << "]}" << std::endl;
    }
    return 0;
}

} // namespace opus_c5_arena
#endif
