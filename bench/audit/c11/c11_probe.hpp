#pragma once

#ifdef _WIN32
#include <barrier>
#include <set>

namespace opus_c11_probe {

using opus_scale_probe::qpc;
using Cpu = std::pair<WORD, BYTE>;
constexpr auto jobs_per_lane = opus_c8_probe::per_lane;
constexpr auto chunk = opus_c8_probe::chunk_bytes;
constexpr std::uint8_t marker = 81;
constexpr std::size_t compute_steps = 10'000;
constexpr std::size_t compute_seeds = 64;

enum class Role { occt, arithmetic, compute, memory };

Role role_from(const std::string& value) {
    if (value == "occt") return Role::occt;
    if (value == "arithmetic") return Role::arithmetic;
    if (value == "compute") return Role::compute;
    if (value == "memory") return Role::memory;
    throw std::runtime_error("Unknown C11 lane role");
}

const char* role_name(Role role) {
    switch (role) {
    case Role::occt: return "occt";
    case Role::arithmetic: return "arithmetic";
    case Role::compute: return "compute";
    case Role::memory: return "memory";
    }
    throw std::runtime_error("Unknown C11 lane role");
}

bool fixed_jobs(Role role) { return role == Role::occt || role == Role::arithmetic; }

struct Placement {
    Role role;
    Cpu cpu;
    std::uint64_t target_per_second;
};

Cpu current_cpu() {
    PROCESSOR_NUMBER result{};
    GetCurrentProcessorNumberEx(&result);
    return {result.Group, result.Number};
}

void pin(Cpu cpu) {
    GROUP_AFFINITY affinity{};
    affinity.Group = cpu.first;
    affinity.Mask = KAFFINITY{1} << cpu.second;
    if (!SetThreadGroupAffinity(GetCurrentThread(), &affinity, nullptr) || current_cpu() != cpu)
        throw std::runtime_error("The C11 lane could not bind to its requested CPU");
}

struct Region {
    std::vector<std::uint8_t> source, target;

    void first_touch(std::size_t bytes) {
        if (source.empty()) {
            source.assign(bytes, marker);
            target.assign(bytes, 16);
        }
    }
};

class Pacer {
public:
    explicit Pacer(std::uint64_t rate) : rate_(rate) {
        if (rate_) {
            constexpr DWORD high_resolution = 0x00000002;
            timer_ = CreateWaitableTimerExW(nullptr, nullptr, high_resolution, TIMER_ALL_ACCESS);
            if (!timer_) throw std::runtime_error("C11 bandwidth pacing requires a high-resolution waitable timer");
        }
    }

    Pacer(const Pacer&) = delete;
    Pacer& operator=(const Pacer&) = delete;

    ~Pacer() { if (timer_) CloseHandle(timer_); }

    template <class Active>
    bool next(std::uint64_t epoch, std::uint64_t units, std::uint64_t frequency, Active active) {
        if (!timer_) return active();
        auto expected = epoch + static_cast<std::uint64_t>(static_cast<long double>(units) * frequency / rate_);
        while (active()) {
            auto now = qpc();
            if (now >= expected) return true;
            auto ahead = std::min(expected - now, frequency / 200);  // Recheck the stop condition within 5 ms.
            LARGE_INTEGER relative{};
            relative.QuadPart = -static_cast<LONGLONG>(std::max<std::uint64_t>(1, (ahead * 10'000'000) / frequency));
            if (!SetWaitableTimer(timer_, &relative, 0, nullptr, nullptr, FALSE)
                || WaitForSingleObject(timer_, INFINITE) != WAIT_OBJECT_0)
                throw std::runtime_error("C11 bandwidth pacing wait failed");
        }
        return false;
    }

private:
    std::uint64_t rate_;
    HANDLE timer_{};
};

struct Lane {
    DWORD tid = 0;
    std::uint64_t start = 0, end = 0, windows_reference_ticks = 0, cpu_time_100ns = 0, output = 0;
    std::size_t count = 0;
};

struct Work {
    const std::vector<Placement>& placement;
    const std::size_t rotation;
    const std::uint64_t frequency, active_ticks;
    const std::size_t bytes_per_buffer;
    std::vector<Region*> buffers;
    std::atomic<std::size_t> remaining;
    std::uint64_t epoch = 0;
    std::barrier<> begin, synchronize_epoch;
    std::vector<Lane> lanes;
    std::vector<std::vector<Candidate>> geometry;
    std::vector<std::exception_ptr> errors;

    Work(const std::vector<Placement>& rows, std::size_t offset, std::uint64_t hz, std::uint64_t active,
         std::size_t bytes, std::vector<Region*> memory)
        : placement(rows), rotation(offset), frequency(hz), active_ticks(active), bytes_per_buffer(bytes),
          buffers(std::move(memory)), remaining(std::count_if(rows.begin(), rows.end(),
              [](const auto& row) { return fixed_jobs(row.role); })), begin(static_cast<std::ptrdiff_t>(rows.size())),
          synchronize_epoch(static_cast<std::ptrdiff_t>(rows.size())), lanes(rows.size()), geometry(rows.size()), errors(rows.size()) {}

    std::size_t body(std::size_t lane, std::size_t index) const {
        const auto cpu = placement[lane].cpu;
        return (rotation + index + cpu.first + cpu.second) % body_count;
    }

    std::size_t compute_seed(std::size_t lane, std::size_t index) const {
        const auto cpu = placement[lane].cpu;
        return (rotation + index + cpu.first + cpu.second) % compute_seeds;
    }

    void run_lane(std::size_t lane) {
        const auto placement_row = placement[lane];
        const auto role = placement_row.role;
        std::optional<Pacer> pacer;
        try {
            pin(placement_row.cpu);
            lanes[lane].tid = GetCurrentThreadId();
            if (role == Role::occt) geometry[lane].reserve(jobs_per_lane);
            if (role == Role::memory) buffers[lane]->first_touch(bytes_per_buffer);
            if (!fixed_jobs(role)) pacer.emplace(placement_row.target_per_second);
        } catch (...) {
            errors[lane] = std::current_exception();
        }
        begin.arrive_and_wait();
        if (lane == 0) {
            try { epoch = qpc(); }
            catch (...) { errors[lane] = std::current_exception(); }
        }
        synchronize_epoch.arrive_and_wait();
        try {
            if (!errors[lane]) run_bound(lane, pacer);
        } catch (...) {
            errors[lane] = std::current_exception();
        }
        if (fixed_jobs(role)) remaining.fetch_sub(1, std::memory_order_release);
    }

    void run_bound(std::size_t lane, std::optional<Pacer>& pacer) {
        if (!epoch) throw std::runtime_error("C11 common clock was not established");
        auto& row = lanes[lane];
        const auto role = placement[lane].role;
        const auto before_cpu = opus_c7_probe::elapsed_cpu(false);
        const auto before_cycles = opus_pool_probe::thread_cycles();
        row.start = qpc();
        if (fixed_jobs(role)) {
            for (; row.count < jobs_per_lane; ++row.count) {
                const auto shape = body(lane, row.count);
                if (role == Role::occt) geometry[lane].push_back(evaluate_candidate(shape, nullptr, nullptr));
                else row.output ^= opus_publication_probe::digest_arithmetic(shape, opus_c7_probe::compute_steps);
            }
        } else {
            const auto still_active = [&] {
                return active_ticks ? qpc() < epoch + active_ticks : remaining.load(std::memory_order_acquire) != 0;
            };
            const auto units_per_chunk = role == Role::memory ? 2 * chunk : 1;
            while (pacer->next(epoch, row.count * units_per_chunk, frequency, still_active)) {
                if (role == Role::memory) {
                    auto& region = *buffers[lane];
                    const auto offset = (row.count % (bytes_per_buffer / chunk)) * chunk;
                    std::memcpy(region.target.data() + offset, region.source.data() + offset, chunk);
                    std::atomic_signal_fence(std::memory_order_seq_cst);
                    row.output += region.target[offset];
                } else {
                    row.output ^= opus_publication_probe::digest_arithmetic(compute_seed(lane, row.count), compute_steps);
                }
                ++row.count;
            }
        }
        row.end = qpc();
        row.windows_reference_ticks = opus_pool_probe::thread_cycles() - before_cycles;
        row.cpu_time_100ns = opus_c7_probe::elapsed_cpu(false) - before_cpu;
        if (current_cpu() != placement[lane].cpu) throw std::runtime_error("C11 changed a pinned CPU during its arm");
    }
};

std::size_t verify(const Work& work, const opus_scale_probe::Baseline& baseline,
                   const std::array<std::uint64_t, compute_seeds>& compute_witnesses) {
    for (const auto& error : work.errors) if (error) std::rethrow_exception(error);
    std::size_t exact = 0;
    for (std::size_t lane = 0; lane < work.lanes.size(); ++lane) {
        const auto role = work.placement[lane].role;
        const auto& row = work.lanes[lane];
        if (!row.count) throw std::runtime_error("C11 role produced no useful work");
        if (role == Role::occt) {
            if (row.count != jobs_per_lane) throw std::runtime_error("C11 changed the fixed C8 work count");
            for (std::size_t i = 0; i < row.count; ++i) {
                const auto& result = work.geometry[lane][i];
                const auto& expected = baseline[work.body(lane, i)];
                if (result.witness != expected.candidate.witness || result.cut_history != expected.candidate.cut_history
                    || result.fillet_history != expected.candidate.fillet_history || brep(result.shape) != expected.body
                    || opus_pool_probe::reference_bytes(result) != expected.references)
                    throw std::runtime_error("C11 changed exact geometry, history or references");
                ++exact;
            }
        } else if (role == Role::memory) {
            const auto& region = *work.buffers[lane];
            const auto length = std::min(work.bytes_per_buffer, row.count * chunk);
            if (row.output != row.count * marker || std::memcmp(region.source.data(), region.target.data(), length))
                throw std::runtime_error("C11 memory stream output changed");
        } else {
            std::uint64_t expected = 0;
            for (std::size_t i = 0; i < row.count; ++i)
                expected ^= role == Role::arithmetic
                    ? opus_publication_probe::digest_arithmetic(work.body(lane, i), opus_c7_probe::compute_steps)
                    : compute_witnesses[work.compute_seed(lane, i)];
            if (expected != row.output) throw std::runtime_error("C11 arithmetic stream output changed");
        }
    }
    return exact;
}

int run(int argc, char** argv) {
    if (argc != 4) throw std::runtime_error("Use --c11-measure fixture-folder buffer-mib-per-direction");
    const auto buffer_mib = std::stoull(argv[3]);
    if (!buffer_mib || buffer_mib > std::numeric_limits<std::size_t>::max() / chunk)
        throw std::runtime_error("Invalid C11 memory buffer size");
    const auto bytes = static_cast<std::size_t>(buffer_mib) * chunk;
    const auto baseline = opus_scale_probe::compose_baseline(argv[2]);
    std::array<std::uint64_t, compute_seeds> compute_witnesses{};
    for (std::size_t i = 0; i < compute_seeds; ++i)
        compute_witnesses[i] = opus_publication_probe::digest_arithmetic(i, compute_steps);
    opus_publication_probe::ready(baseline);
    const auto frequency = opus_scale_probe::frequency();
    std::map<Cpu, Region> per_cpu;
    std::map<std::size_t, std::unique_ptr<opus_pool_probe::PersistentPoolFor<Work>>> pools;
    std::string line;
    while (std::getline(std::cin, line) && line != "stop") {
        std::istringstream input(line);
        std::size_t active_ms, width, rotation;
        if (!(input >> active_ms >> rotation >> width) || !width || width > GetActiveProcessorCount(ALL_PROCESSOR_GROUPS)
            || active_ms >= 500) throw std::runtime_error("Invalid C11 workload header");
        std::vector<Placement> rows;
        std::vector<Region*> buffers;
        std::set<Cpu> seen;
        std::string tag;
        for (std::size_t lane = 0; lane < width; ++lane) {
            unsigned group, cpu;
            std::uint64_t target;
            if (!(input >> tag >> group >> cpu >> target) || group >= GetActiveProcessorGroupCount()
                || cpu >= GetActiveProcessorCount(static_cast<WORD>(group)) || cpu >= std::numeric_limits<KAFFINITY>::digits)
                throw std::runtime_error("Invalid C11 role/CPU/rate placement");
            Cpu location{static_cast<WORD>(group), static_cast<BYTE>(cpu)};
            const auto role = role_from(tag);
            if (!seen.insert(location).second || (active_ms && (fixed_jobs(role) || target)) || (fixed_jobs(role) && target))
                throw std::runtime_error("Repeated CPU or incompatible C11 rate");
            rows.push_back({role, location, target});
            buffers.push_back(role == Role::memory ? &per_cpu[location] : nullptr);
        }
        if (input >> tag || (!active_ms && std::none_of(rows.begin(), rows.end(), [](const auto& row) { return fixed_jobs(row.role); })))
            throw std::runtime_error("C11 command has trailing fields or no foreground role");
        if (!pools.contains(width)) pools[width] = std::make_unique<opus_pool_probe::PersistentPoolFor<Work>>(width);
        Work work(rows, rotation % body_count, frequency, (active_ms * frequency) / 1000, bytes, std::move(buffers));
        const auto begin = qpc();
        pools.at(width)->execute(work);
        const auto end = qpc();
        const auto checked_at = verify(work, baseline, compute_witnesses);
        std::cout << "{\"start_qpc\":" << begin << ",\"end_qpc\":" << end << ",\"common_epoch_qpc\":" << work.epoch
                  << ",\"pid\":" << GetCurrentProcessId() << ",\"verified_exact_bodies\":" << checked_at << ",\"lanes\":[";
        for (std::size_t lane = 0; lane < rows.size(); ++lane) {
            const auto& row = work.lanes[lane];
            const auto& place = rows[lane];
            std::cout << (lane ? "," : "") << "{\"group\":" << place.cpu.first << ",\"cpu\":" << unsigned(place.cpu.second)
                      << ",\"role\":\"" << role_name(place.role) << "\",\"tid\":" << row.tid << ",\"job_count\":" << row.count
                      << ",\"start_qpc\":" << row.start << ",\"end_qpc\":" << row.end << ",\"work_digest\":" << row.output
                      << ",\"windows_reference_ticks\":" << row.windows_reference_ticks << ",\"cpu_100ns\":" << row.cpu_time_100ns
                      << ",\"target_per_second\":" << place.target_per_second
                      << ",\"useful_copy_bytes\":" << (place.role == Role::memory ? 2 * row.count * chunk : 0)
                      << ",\"compute_iterations\":" << (place.role == Role::compute ? row.count * compute_steps : 0) << '}';
        }
        std::cout << "]}" << std::endl;
    }
    return 0;
}

} // namespace opus_c11_probe
#endif
