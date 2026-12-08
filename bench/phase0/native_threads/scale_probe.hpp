#pragma once

namespace opus_scale_probe {
#ifdef _WIN32

using Baseline = std::vector<opus_pool_probe::Baseline>;
using CandidateBuilder = Candidate (*)(std::size_t);

std::uint64_t qpc() {
    LARGE_INTEGER value;
    if (!QueryPerformanceCounter(&value)) {
        throw std::runtime_error("Cannot read the native Windows performance counter");
    }
    return value.QuadPart;
}

std::uint64_t frequency() {
    LARGE_INTEGER value;
    if (!QueryPerformanceFrequency(&value) || value.QuadPart <= 0) {
        throw std::runtime_error("Cannot determine the native Windows performance-counter frequency");
    }
    return value.QuadPart;
}

DWORD_PTR cpu_mask(std::size_t logical) {
    if (logical >= std::numeric_limits<DWORD_PTR>::digits) {
        throw std::runtime_error("Use an available Group 0 logical CPU");
    }
    return DWORD_PTR{1} << logical;
}

struct Job {
    Candidate candidate;
    JobProfile profile;
    std::uint64_t build_qpc = 0;
};

struct Lane {
    std::uint64_t begin = 0;
    std::uint64_t end = 0;
    std::uint64_t cycles = 0;
    std::size_t cpu = 0;
};

struct Work {
    std::vector<std::size_t> order;
    std::vector<std::size_t> cores;
    std::array<Job, body_count> jobs;
    std::vector<Lane> lanes;
    std::vector<std::exception_ptr> failures;
    bool profiled;
    CandidateBuilder builder;

    Work(std::vector<std::size_t> input, std::vector<std::size_t> affinity, bool profile,
         CandidateBuilder evaluate_body = nullptr)
        : order(std::move(input)), cores(std::move(affinity)),
          lanes(cores.size()), failures(cores.size()), profiled(profile), builder(evaluate_body) {}

    void run_lane(std::size_t lane) {
        try {
            auto core = cores[lane];
            if (!SetThreadAffinityMask(GetCurrentThread(), cpu_mask(core))) {
                throw std::runtime_error("Cannot retain the requested lane affinity");
            }
            auto cycles_begin = opus_pool_probe::thread_cycles();
            auto begin = qpc();
            if (GetCurrentProcessorNumber() != core) {
                throw std::runtime_error("Lane started outside its requested logical CPU");
            }
            for (std::size_t position = lane; position < order.size(); position += lanes.size()) {
                auto index = order[position];
                auto& job = jobs[index];
                if (profiled) {
                    for (auto& feature : job.profile) {
                        feature.cycle_profile = true;
                    }
                }
                if (builder) {
                    auto start = qpc();
                    job.candidate = builder(index);
                    job.build_qpc = qpc() - start;
                } else {
                    job.candidate = evaluate_candidate(index, nullptr, nullptr, profiled ? &job.profile : nullptr);
                }
            }
            auto end = qpc();
            auto cycles_end = opus_pool_probe::thread_cycles();
            if (GetCurrentProcessorNumber() != core || end <= begin || cycles_end <= cycles_begin) {
                throw std::runtime_error("Invalid lane affinity or clocks");
            }
            lanes[lane] = {begin, end, cycles_end - cycles_begin, core};
        } catch (...) {
            failures[lane] = std::current_exception();
        }
    }
};

Baseline compose_baseline(const std::filesystem::path& directory, CandidateBuilder builder = nullptr) {
    Baseline baseline;
    baseline.reserve(body_count);
    for (std::size_t index = 0; index < body_count; ++index) {
        auto current = builder ? builder(index) : evaluate_candidate(index);
        auto body = brep(current.shape);
        auto refs = opus_pool_probe::reference_bytes(current);
        baseline.push_back({std::move(current), std::move(body), std::move(refs)});
    }
    opus_pool_probe::export_baseline(baseline, directory);
    return baseline;
}

void verify(const Work& work, const Baseline& baseline) {
    for (const auto& error : work.failures) {
        if (error) {
            std::rethrow_exception(error);
        }
    }
    for (auto index : work.order) {
        const auto& job = work.jobs[index];
        const auto& actual = job.candidate;
        const auto& expected = baseline[index];
        if (actual.recomputed_count != expected.candidate.recomputed_count
            || actual.witness != expected.candidate.witness
            || actual.cut_history != expected.candidate.cut_history
            || actual.fillet_history != expected.candidate.fillet_history
            || brep(actual.shape) != expected.body
            || opus_pool_probe::reference_bytes(actual) != expected.references) {
            throw std::runtime_error("Native thread/process result changed body or references at " + std::to_string(41 + index));
        }
        if (work.profiled) {
            for (const auto& feature : job.profile) {
                if (feature.cycle_error || !feature.total_cycles) {
                    throw std::runtime_error("Native phase cycle capture failed");
                }
            }
        }
    }
}

void print_profile(const JobProfile& phases) {
    std::cout << '{';
    for (std::size_t i = 0; i < phases.size(); ++i) {
        const auto& feature = phases[i];
        std::cout << (i ? "," : "") << std::quoted(feature_names[i]) << ":{\"total_ms\":" << millis(feature.total)
                  << ",\"total_cycles\":" << feature.total_cycles << ",\"phases\":{";
        for (std::size_t phase = 0; phase < call_names.size(); ++phase) {
            std::cout << (phase ? "," : "") << std::quoted(call_names[phase])
                      << ":{\"wall_ms\":" << millis(feature.elapsed[phase])
                      << ",\"cycles\":" << feature.cycles[phase] << ",\"calls\":" << feature.calls[phase] << '}';
        }
        std::cout << "}}";
    }
    std::cout << '}';
}

void response(const Work& work, std::uint64_t offered, std::uint64_t completed, std::uint64_t cycles) {
    std::cout << "{\"offered_qpc\":" << offered << ",\"completed_qpc\":" << completed
              << ",\"process_cycles\":" << cycles << ",\"lanes\":[";
    for (std::size_t i = 0; i < work.lanes.size(); ++i) {
        const auto& lane = work.lanes[i];
        std::cout << (i ? "," : "") << "{\"begin_qpc\":" << lane.begin << ",\"end_qpc\":" << lane.end
                  << ",\"thread_cycles\":" << lane.cycles << ",\"core\":" << lane.cpu << ",\"jobs\":[";
        for (std::size_t position = i; position < work.order.size(); position += work.lanes.size()) {
            std::cout << (position == i ? "" : ",") << "{\"width_mm\":" << 41 + work.order[position];
            if (work.profiled) {
                std::cout << ",\"features\":";
                print_profile(work.jobs[work.order[position]].profile);
            }
            std::cout << '}';
        }
        std::cout << "]}";
    }
    std::cout << "]}" << std::endl;
}

void ready(const Baseline& baseline) {
    std::cout << std::boolalpha << std::setprecision(std::numeric_limits<double>::max_digits10)
              << "{\"allocator\":" << opus_allocator_probe::inspect().json() << ",\"qpc_frequency\":" << frequency()
              << ",\"witnesses\":[";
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

std::size_t read_width(std::istringstream& input) {
    std::size_t width;
    if (!(input >> width) || width < 41 || width > 48) {
        throw std::runtime_error("Scale probe requires widths 41–48");
    }
    return width - 41;
}

bool read_profile(std::istringstream& input) {
    int number;
    if (!(input >> number) || (number != 0 && number != 1)) {
        throw std::runtime_error("Scale probe requires a profiling flag of 0 or 1");
    }
    return number != 0;
}

int thread_driver(int argc, char** argv) {
    if (argc != 3 + body_count) {
        throw std::runtime_error("Use --scale-thread-probe output-directory and eight physical logical CPU IDs");
    }
    std::vector<std::size_t> cores;
    for (std::size_t i = 0; i < body_count; ++i) {
        cores.push_back(std::stoul(argv[3 + i]));
    }
    auto baseline = compose_baseline(argv[2]);
    opus_pool_probe::PersistentPoolFor<Work> solo(1);
    opus_pool_probe::PersistentPoolFor<Work> persistent(cores.size());
    ready(baseline);
    std::string command;
    while (std::getline(std::cin, command) && command != "stop") {
        std::istringstream input(command);
        std::string mode;
        input >> mode;
        if (mode != "one" && mode != "fresh" && mode != "persistent") {
            throw std::runtime_error("Unknown native thread condition");
        }
        auto profiled = read_profile(input);
        std::vector<std::size_t> order;
        for (std::size_t i = 0; i < body_count; ++i) {
            auto index = read_width(input);
            if (std::find(order.begin(), order.end(), index) != order.end()) {
                throw std::runtime_error("Scale-probe body IDs must be unique");
            }
            order.push_back(index);
        }
        Work work(std::move(order), mode == "one" ? std::vector<std::size_t>{cores.front()} : cores, profiled);
        auto cycles_begin = process_cycles();
        auto offered = qpc();
        if (mode == "fresh") {
            opus_pool_probe::fresh_pool(work);
        } else if (mode == "one") {
            solo.execute(work);
        } else {
            persistent.execute(work);
        }
        auto end = qpc();
        auto cycles = process_cycles() - cycles_begin;
        verify(work, baseline);
        response(work, offered, end, cycles);
    }
    return 0;
}

class StartGate {
public:
    explicit StartGate(const char* name) : handle_(OpenEventA(SYNCHRONIZE, false, name)) {
        if (!handle_) {
            throw std::runtime_error("Could not open the native process launch gate");
        }
    }

    ~StartGate() { CloseHandle(handle_); }

    void wait() const {
        if (WaitForSingleObject(handle_, 60'000) != WAIT_OBJECT_0) {
            throw std::runtime_error("Native process launch gate did not open within 60 seconds");
        }
    }

private:
    HANDLE handle_;
};

int process_lane(int argc, char** argv) {
    if (argc != 5) {
        throw std::runtime_error("Use --scale-process-lane output-directory named-event logical-cpu");
    }
    auto core = std::stoul(argv[4]);
    if (!SetProcessAffinityMask(GetCurrentProcess(), cpu_mask(core))) {
        throw std::runtime_error("Cannot place the native process on its matching physical core");
    }
    StartGate gate(argv[3]);
    auto baseline = compose_baseline(argv[2]);
    ready(baseline);
    std::string command;
    while (std::getline(std::cin, command) && command != "stop") {
        std::istringstream input(command);
        auto profiled = read_profile(input);
        auto index = read_width(input);
        Work work({index}, {core}, profiled);
        std::cout << "{\"waiting\":true}" << std::endl;
        gate.wait();
        auto cycles_begin = process_cycles();
        auto offered = qpc();
        work.run_lane(0);
        auto end = qpc();
        auto cycles = process_cycles() - cycles_begin;
        verify(work, baseline);
        response(work, offered, end, cycles);
    }
    return 0;
}

#endif
} // namespace opus_scale_probe
