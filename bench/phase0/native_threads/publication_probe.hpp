#pragma once

#ifdef _WIN32
#include <cstddef>
#include <fcntl.h>
#include <io.h>
#include <psapi.h>
#if defined(OPUS_MIMALLOC_REDIRECT)
#include <mimalloc-stats.h>
#endif

namespace opus_publication_probe {

using opus_scale_probe::qpc;
using opus_scale_probe::cpu_mask;
using opus_scale_probe::Work;
using opus_scale_probe::Baseline;
using StageTopology = NCollection_IndexedMap<TopoDS_Shape, TopTools_ShapeMapHasher>;

struct Memory {
    DWORD faults;
    std::size_t working_set;
    std::size_t private_commit;
    std::array<std::int64_t, 4> calls{};
    bool allocator_calls = false;
};

Memory memory() {
    PROCESS_MEMORY_COUNTERS_EX windows{};
    windows.cb = sizeof(windows);
    if (!K32GetProcessMemoryInfo(GetCurrentProcess(), reinterpret_cast<PROCESS_MEMORY_COUNTERS*>(&windows),
                                  windows.cb)) {
        throw std::runtime_error("Unable to read process page faults and committed bytes");
    }
    Memory result{windows.PageFaultCount, windows.WorkingSetSize, windows.PrivateUsage};
#if defined(OPUS_MIMALLOC_REDIRECT)
    if (mi_is_redirected()) {
        mi_stats_t_decl(stats);
        result.allocator_calls = mi_stats_get(&stats);
        if (result.allocator_calls) {
            result.calls = {stats.mmap_calls.total, stats.commit_calls.total,
                            stats.purge_calls.total, stats.reset_calls.total};
        }
    }
#endif
    return result;
}

void print_memory(const Memory& value) {
    std::cout << "{\"page_faults\":" << value.faults << ",\"working_set\":" << value.working_set
              << ",\"private_commit\":" << value.private_commit << ",\"mimalloc_os_calls\":";
    if (value.allocator_calls) {
        std::cout << "{\"reserve_map\":" << value.calls[0] << ",\"commit\":" << value.calls[1]
                  << ",\"purge\":" << value.calls[2] << ",\"reset\":" << value.calls[3] << '}';
    } else {
        std::cout << "null";
    }
    std::cout << '}';
}

void ready(const Baseline& baseline) {
    std::uint64_t committed_arena = 0;
    long eager_commit = -1;
    long purge_delay = -1;
    std::uint64_t reservation_option = 0;
    auto starting_memory = memory();
#if defined(OPUS_MIMALLOC_REDIRECT)
    eager_commit = mi_option_get(mi_option_arena_eager_commit);
    purge_delay = mi_option_get(mi_option_purge_delay);
    reservation_option = mi_option_get_size(mi_option_arena_reserve);
    if (const auto* mib = std::getenv("OPUS_PROBE_COMMITTED_ARENA_MIB")) {
        auto bytes = std::stoull(mib) * 1024 * 1024;
        mi_arena_id_t id{};
        if (!mi_is_redirected() || eager_commit != 1
            || mi_reserve_os_memory_ex(bytes, true, false, false, &id) != 0) {
            throw std::runtime_error("The requested mimalloc committed OS arena could not be reserved");
        }
        std::size_t area_size = 0;
        auto* area = static_cast<std::byte*>(mi_arena_area(id, &area_size));
        if (!area || area_size < bytes) {
            throw std::runtime_error("The reserved mimalloc arena was smaller than requested");
        }
        while (committed_arena < bytes) {
            MEMORY_BASIC_INFORMATION region{};
            if (!VirtualQuery(area + committed_arena, &region, sizeof(region)) || region.State != MEM_COMMIT
                || !region.RegionSize) {
                throw std::runtime_error("VirtualQuery did not confirm the requested committed pages");
            }
            auto size = reinterpret_cast<std::uintptr_t>(region.BaseAddress) + region.RegionSize
                        - reinterpret_cast<std::uintptr_t>(area + committed_arena);
            committed_arena += std::min<std::uint64_t>(size, bytes - committed_arena);
        }
    }
#endif
    auto ready_memory = memory();
    std::cout << std::boolalpha << std::setprecision(std::numeric_limits<double>::max_digits10)
              << "{\"allocator\":" << opus_allocator_probe::inspect().json()
              << ",\"qpc_frequency\":" << opus_scale_probe::frequency() << ",\"pid\":" << GetCurrentProcessId()
              << ",\"arena_eager_commit\":" << eager_commit << ",\"arena_reservation_bytes\":" << reservation_option
              << ",\"purge_delay_ms\":" << purge_delay
              << ",\"verified_reserved_and_committed_bytes\":" << committed_arena << ",\"memory_before_reservation\":";
    print_memory(starting_memory);
    std::cout << ",\"memory_after_reservation\":";
    print_memory(ready_memory);
    std::cout << ",\"witnesses\":[";
    for (std::size_t i = 0; i < baseline.size(); ++i) {
        if (i) {
            std::cout << ',';
        }
        json_witness(baseline[i].candidate, 41 + i);
    }
    std::cout << ']';
    json_runtime("");
    std::cout << '}' << std::endl;
}

using MemberBindings = std::array<std::pair<int, int>, 2>;

MemberBindings validate_for_owner(const Candidate& candidate, const Candidate& expected) {
    if (candidate.shape.IsNull() || candidate.witness != expected.witness
        || candidate.cut_history != expected.cut_history || candidate.fillet_history != expected.fillet_history
        || !BRepCheck_Analyzer(candidate.shape).IsValid()) {
        throw std::runtime_error("Published body has incorrect geometry or history");
    }
    StageTopology topology;
    TopExp::MapShapes(candidate.shape, topology);
    MemberBindings bindings;
    const auto& refs = candidate.stages.back().stage.references;
    const auto& expected_refs = expected.stages.back().stage.references;
    for (std::size_t i = 0; i < refs.size(); ++i) {
        auto index = topology.FindIndex(refs[i]);
        if (index <= 0 || refs[i].ShapeType() != expected_refs[i].ShapeType()
            || refs[i].Orientation() != expected_refs[i].Orientation()) {
            throw std::runtime_error("Published body did not resolve its named member orientation and membership");
        }
        bindings[i] = {index, static_cast<int>(refs[i].Orientation())};
    }
    return bindings;
}

void print_lanes(const Work& work) {
    std::cout << '[';
    for (std::size_t i = 0; i < work.lanes.size(); ++i) {
        const auto& lane = work.lanes[i];
        std::cout << (i ? "," : "") << "{\"core\":" << lane.cpu << ",\"start\":" << lane.begin
                  << ",\"end\":" << lane.end << ",\"thread_cycles\":" << lane.cycles << '}';
    }
    std::cout << ']';
}

void ensure_worker_succeeded(const Work& work) {
    for (const auto& error : work.failures) {
        if (error) {
            std::rethrow_exception(error);
        }
    }
}

std::uint64_t digest_arithmetic(std::size_t width, std::size_t loops) {
    std::uint64_t value = 0xada0de5a91767afeULL ^ width;
    for (std::size_t i = 0; i < loops; ++i) {
        value ^= value >> 12;
        value ^= value << 25;
        value ^= value >> 27;
        value *= 0x2545F4914F6CDD1DULL;
    }
    return value;
}

struct Control {
    std::vector<std::size_t> order;
    const std::vector<std::size_t>& cores;
    std::size_t loops;
    std::vector<opus_scale_probe::Lane> lanes;
    std::array<std::uint64_t, body_count> outcomes{};
    std::array<bool, body_count> failed{};

    void run_lane(std::size_t lane) {
        try {
            auto core = cores[lane];
            if (!SetThreadAffinityMask(GetCurrentThread(), cpu_mask(core)) || GetCurrentProcessorNumber() != core) {
                failed[lane] = true;
                return;
            }
            auto cycles = opus_pool_probe::thread_cycles();
            auto started = qpc();
            for (std::size_t i = lane; i < order.size(); i += lanes.size()) {
                auto index = order[i];
                outcomes[index] = digest_arithmetic(index + 41, loops);
            }
            auto ended = qpc();
            lanes[lane] = {started, ended, opus_pool_probe::thread_cycles() - cycles, core};
        } catch (...) {
            failed[lane] = true;
        }
    }
};

std::vector<std::size_t> input_order(std::istringstream& stream) {
    std::vector<std::size_t> order;
    for (std::size_t i = 0; i < body_count; ++i) {
        auto index = opus_scale_probe::read_width(stream);
        if (std::find(order.begin(), order.end(), index) != order.end()) {
            throw std::runtime_error("Duplicate publication job");
        }
        order.push_back(index);
    }
    return order;
}

void thread_control(const std::vector<std::size_t>& cores, std::istringstream& stream,
                    opus_pool_probe::PersistentPoolFor<Control>& pool) {
    std::size_t loops = 0;
    if (!(stream >> loops) || loops < 1) {
        throw std::runtime_error("The nonallocating control requires a positive loop count");
    }
    Control control{input_order(stream), cores, loops, std::vector<opus_scale_probe::Lane>(cores.size())};
    auto before = memory();
    auto started = qpc();
    pool.execute(control);
    auto ended = qpc();
    auto after = memory();
    if (std::any_of(control.failed.begin(), control.failed.end(), [](bool value) { return value; })) {
        throw std::runtime_error("The arithmetic control changed affinity");
    }
    std::cout << "{\"offer\":" << started << ",\"published\":" << ended << ",\"outcomes\":";
    json_list(control.outcomes);
    std::cout << ",\"lanes\":[";
    for (std::size_t i = 0; i < control.lanes.size(); ++i) {
        const auto& lane = control.lanes[i];
        std::cout << (i ? "," : "") << "{\"core\":" << lane.cpu << ",\"start\":" << lane.begin
                  << ",\"end\":" << lane.end << ",\"thread_cycles\":" << lane.cycles << '}';
    }
    std::cout << "],\"memory_before\":";
    print_memory(before);
    std::cout << ",\"memory_after\":";
    print_memory(after);
    std::cout << '}' << std::endl;
}

int thread_driver(int argc, char** argv, opus_scale_probe::CandidateBuilder builder = nullptr) {
    if (argc != 3 + body_count) {
        throw std::runtime_error("Use --publication-threads output-directory eight physical logical CPU IDs");
    }
    std::vector<std::size_t> cores;
    for (std::size_t i = 0; i < body_count; ++i) {
        cores.push_back(std::stoul(argv[3 + i]));
    }
    auto baseline = opus_scale_probe::compose_baseline(argv[2], builder);
    std::vector<std::size_t> first{cores.front()};
    std::vector<std::size_t> first_four(cores.begin(), cores.begin() + 4);
    opus_pool_probe::PersistentPoolFor<Work> solo(1);
    opus_pool_probe::PersistentPoolFor<Work> threaded(cores.size());
    std::optional<opus_pool_probe::PersistentPoolFor<Work>> four;
    if (builder) {
        four.emplace(first_four.size());
    }
    opus_pool_probe::PersistentPoolFor<Control> control1(1);
    opus_pool_probe::PersistentPoolFor<Control> control8(cores.size());
    ready(baseline);
    std::string command;
    while (std::getline(std::cin, command) && command != "stop") {
        std::istringstream input(command);
        std::string mode;
        input >> mode;
        if (mode == "control1" || mode == "control8") {
            thread_control(mode == "control1" ? first : cores, input, mode == "control1" ? control1 : control8);
            continue;
        }
        if (mode != "one" && mode != "fresh" && mode != "persistent" && (mode != "four" || !four)) {
            throw std::runtime_error("Unknown geometry publication route");
        }
        Work work(input_order(input), mode == "one" ? first : mode == "four" ? first_four : cores, false, builder);
        auto before = memory();
        auto cycles_start = process_cycles();
        auto offer = qpc();
        if (mode == "fresh") {
            opus_pool_probe::fresh_pool(work);
        } else if (mode == "one") {
            solo.execute(work);
        } else if (mode == "four") {
            four->execute(work);
        } else {
            threaded.execute(work);
        }
        auto completed = qpc();
        auto compute_cycles = process_cycles() - cycles_start;
        ensure_worker_succeeded(work);
        for (auto index : work.order) {
            validate_for_owner(work.jobs[index].candidate, baseline[index].candidate);
        }
        auto published = qpc();
        auto after = memory();
        // Full body and member proof remains independent of the production-like local handle check.
        opus_scale_probe::verify(work, baseline);
        std::cout << "{\"offer\":" << offer << ",\"completed\":" << completed << ",\"published\":" << published
                  << ",\"process_cycles\":" << compute_cycles << ",\"lanes\":";
        print_lanes(work);
        if (builder) {
            std::cout << ",\"jobs\":[";
            for (std::size_t i = 0; i < work.order.size(); ++i) {
                auto index = work.order[i];
                std::cout << (i ? "," : "") << "{\"slot\":" << index + 41
                          << ",\"build_qpc\":" << work.jobs[index].build_qpc << '}';
            }
            std::cout << ']';
        }
        std::cout << ",\"memory_before\":";
        print_memory(before);
        std::cout << ",\"memory_after\":";
        print_memory(after);
        std::cout << '}' << std::endl;
    }
    return 0;
}

int process_lane(int argc, char** argv, opus_scale_probe::CandidateBuilder builder = nullptr) {
    if (argc != 5) {
        throw std::runtime_error("Use --publication-process output-directory event logical-CPU");
    }
    if (_setmode(_fileno(stdout), _O_BINARY) < 0) {
        throw std::runtime_error("Could not activate binary B-rep pipe transfer");
    }
    auto core = std::stoul(argv[4]);
    if (!SetProcessAffinityMask(GetCurrentProcess(), cpu_mask(core))) {
        throw std::runtime_error("Could not select the process lane's physical core");
    }
    opus_scale_probe::StartGate gate(argv[3]);
    auto baseline = builder ? Baseline{} : opus_scale_probe::compose_baseline(argv[2]);
    ready(baseline);
    std::string command;
    while (std::getline(std::cin, command) && command != "stop") {
        std::istringstream input(command);
        auto index = opus_scale_probe::read_width(input);
        Work work({index}, {core}, false, builder);
        auto before = memory();
        std::cout << "{\"waiting\":true}" << std::endl;
        gate.wait();
        auto cycles_start = process_cycles();
        work.run_lane(0);
        auto compute_cycles = process_cycles() - cycles_start;
        ensure_worker_succeeded(work);
        auto encode_started = qpc();
        const auto& candidate = work.jobs[index].candidate;
        StageTopology topology;
        TopExp::MapShapes(candidate.shape, topology);
        auto bindings = MemberBindings{};
        const auto& members = candidate.stages.back().stage.references;
        for (std::size_t i = 0; i < members.size(); ++i) {
            bindings[i] = {topology.FindIndex(members[i]), static_cast<int>(members[i].Orientation())};
            if (bindings[i].first <= 0) {
                throw std::runtime_error("The serialized member is missing from the result body");
            }
        }
        auto bytes = brep(candidate.shape);
        auto encoded = qpc();
        std::cout << "{\"bytes\":" << bytes.size() << ",\"width\":" << index + 41
                  << ",\"encode_started\":" << encode_started << ",\"encoded\":" << encoded
                  << ",\"process_cycles\":" << compute_cycles << ",\"lanes\":";
        print_lanes(work);
        if (builder) {
            std::cout << ",\"build_qpc\":" << work.jobs[index].build_qpc;
        }
        std::cout << ",\"bindings\":[[" << bindings[0].first << ',' << bindings[0].second << "],["
                  << bindings[1].first << ',' << bindings[1].second << "]],\"witness\":";
        json_witness(candidate, index + 41);
        std::cout << "}\n";
        std::cout.write(bytes.data(), bytes.size());
        std::cout.flush();
        auto sent = qpc();
        auto after = memory();
        std::cout << "{\"sent\":" << sent << ",\"memory_before\":";
        print_memory(before);
        std::cout << ",\"memory_after\":";
        print_memory(after);
        std::cout << '}' << std::endl;
        // The parent proves the exact transferred bytes and member binding independently.
    }
    return 0;
}

} // namespace opus_publication_probe
#endif
