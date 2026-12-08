#pragma once

#ifdef _WIN32
#include <set>

namespace opus_c6_native {

using opus_scale_probe::qpc;
using Cpu = std::pair<unsigned short, unsigned char>;

Cpu current_cpu() {
    PROCESSOR_NUMBER value{};
    GetCurrentProcessorNumberEx(&value);
    return {value.Group, value.Number};
}

void pin(Cpu cpu) {
    GROUP_AFFINITY affinity{};
    affinity.Group = cpu.first;
    affinity.Mask = opus_scale_probe::cpu_mask(cpu.second);
    if (!SetThreadGroupAffinity(GetCurrentThread(), &affinity, nullptr) || current_cpu() != cpu) {
        throw std::runtime_error("C6 native worker lost its processor group or logical CPU");
    }
}

struct Lane {
    Cpu cpu{};
    std::uint64_t start{}, end{}, cycles{};
    std::size_t jobs{};
};

struct Work {
    const std::vector<std::size_t>& order;
    const std::vector<Cpu>& placement;
    std::vector<Candidate> bodies;
    std::vector<Lane> lanes;
    std::vector<std::exception_ptr> errors;

    Work(const std::vector<std::size_t>& sequence, const std::vector<Cpu>& cpus, std::size_t workers)
        : order(sequence), placement(cpus), bodies(sequence.size()), lanes(workers), errors(workers) {}

    void run_lane(std::size_t worker) {
        try {
            if (!placement.empty()) pin(placement[worker]);
            auto start = qpc();
            auto cycles = opus_pool_probe::thread_cycles();
            std::size_t jobs = 0;
            for (std::size_t i = worker; i < order.size(); i += lanes.size()) {
                bodies[i] = evaluate_candidate(order[i]);
                ++jobs;
            }
            auto cpu = current_cpu();
            if (!placement.empty() && cpu != placement[worker]) {
                throw std::runtime_error("Native worker finished off its assigned CPU");
            }
            lanes[worker] = {cpu, start, qpc(), opus_pool_probe::thread_cycles() - cycles, jobs};
        } catch (...) {
            errors[worker] = std::current_exception();
        }
    }
};

void verify(const Work& work, const opus_scale_probe::Baseline& baseline) {
    for (const auto& error : work.errors) if (error) std::rethrow_exception(error);
    for (std::size_t i = 0; i < work.order.size(); ++i) {
        const auto& original = baseline[work.order[i]];
        const auto& current = work.bodies[i];
        if (current.witness != original.candidate.witness || current.cut_history != original.candidate.cut_history
            || current.fillet_history != original.candidate.fillet_history || brep(current.shape) != original.body
            || opus_pool_probe::reference_bytes(current) != original.references) {
            throw std::runtime_error("Changing native worker count changed exact bytes or named topology");
        }
    }
}

std::vector<Cpu> cpus(int argc, char** argv) {
    std::vector<Cpu> result;
    for (int i = 5; i < argc; ++i) {
        std::string_view input(argv[i]);
        auto colon = input.find(':');
        if (colon == input.npos) throw std::runtime_error("Use group:logical for Windows CPUs");
        auto group = std::stoul(std::string(input.substr(0, colon)));
        auto logical = std::stoul(std::string(input.substr(colon + 1)));
        if (group > 65535 || logical > 63) throw std::runtime_error("Invalid Windows CPU selection");
        result.emplace_back(static_cast<unsigned short>(group), static_cast<unsigned char>(logical));
    }
    if (std::set<Cpu>(result.begin(), result.end()).size() != result.size()) {
        throw std::runtime_error("C6 lanes need distinct logical CPUs");
    }
    return result;
}

int run(int argc, char** argv) {
    if (argc < 5) throw std::runtime_error("Use --c6-native output-dir model-count worker-count [group:logical ...]");
    auto placement = cpus(argc, argv);
    auto jobs = std::stoul(argv[3]);
    auto workers = std::stoul(argv[4]);
    if (!workers || workers > jobs || (placement.size() != workers && !placement.empty())) {
        throw std::runtime_error("C6 native needs an active exact job per lane and either explicit placement or parity-only mode");
    }
    auto baseline = opus_scale_probe::compose_baseline(argv[2]);
    opus_pool_probe::PersistentPoolFor<Work> workers_pool(workers);
    opus_publication_probe::ready(baseline);
    std::string line;
    while (std::getline(std::cin, line) && line != "stop") {
        std::istringstream input(line);
        std::vector<std::size_t> order;
        order.reserve(jobs);
        for (std::size_t i = 0; i < jobs; ++i) order.push_back(opus_scale_probe::read_width(input));
        Work work(order, placement, workers);
        auto start = qpc();
        workers_pool.execute(work);
        auto end = qpc();
        verify(work, baseline);
        std::cout << "{\"start\":" << start << ",\"end\":" << end << ",\"verified_bodies\":" << jobs
                  << ",\"placed\":" << !placement.empty() << ",\"lanes\":[";
        for (std::size_t i = 0; i < work.lanes.size(); ++i) {
            const auto& lane = work.lanes[i];
            std::cout << (i ? "," : "") << "{\"group\":" << lane.cpu.first << ",\"logical\":" << static_cast<int>(lane.cpu.second)
                      << ",\"start\":" << lane.start << ",\"end\":" << lane.end << ",\"cycles\":" << lane.cycles
                      << ",\"jobs\":" << lane.jobs << '}';
        }
        std::cout << "]}" << std::endl;
    }
    return 0;
}

} // namespace opus_c6_native
#endif
