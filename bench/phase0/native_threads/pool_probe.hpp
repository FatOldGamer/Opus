#pragma once

#include <condition_variable>
#include <mutex>

namespace opus_pool_probe {
#ifdef _WIN32

struct LaneSample {
    std::uint64_t cycles = 0;
    double work_ms = 0;
    std::size_t jobs = 0;
};

std::uint64_t thread_cycles() {
    ULONG64 cycles;
    if (!QueryThreadCycleTime(GetCurrentThread(), &cycles)) {
        throw std::runtime_error("QueryThreadCycleTime could not observe a pool worker");
    }
    return cycles;
}

using WorkOrder = std::vector<std::size_t>;

struct Work {
    const WorkOrder& order;
    std::vector<Candidate> results;
    std::vector<LaneSample> lanes;
    std::vector<std::exception_ptr> failures;

    Work(const WorkOrder& sequence, std::size_t workers)
        : order(sequence), results(sequence.size()), lanes(workers), failures(workers) {}

    void run_lane(std::size_t lane) {
        try {
            std::size_t jobs = 0;
            auto starting_cycles = thread_cycles();
            auto started = Clock::now();
            for (std::size_t position = lane; position < order.size(); position += lanes.size()) {
                auto index = order[position];
                results[index] = evaluate_candidate(index);
                ++jobs;
            }
            auto elapsed = Clock::now() - started;
            lanes[lane] = {thread_cycles() - starting_cycles, millis(elapsed), jobs};
        } catch (...) {
            failures[lane] = std::current_exception();
        }
    }
};

template <typename WorkItem>
class PersistentPoolFor {
public:
    explicit PersistentPoolFor(std::size_t workers) {
        workers_.reserve(workers);
        try {
            for (std::size_t lane = 0; lane < workers; ++lane) {
                workers_.emplace_back([this, lane] { worker(lane); });
            }
        } catch (...) {
            stop();
            throw;
        }
        std::unique_lock lock(mutex_);
        done_.wait(lock, [&] { return started_ == workers; });
    }

    ~PersistentPoolFor() { stop(); }

    void execute(WorkItem& work) {
        std::unique_lock lock(mutex_);
        work_ = &work;
        remaining_ = workers_.size();
        ++generation_;
        ready_.notify_all();
        done_.wait(lock, [&] { return remaining_ == 0; });
        work_ = nullptr;
    }

private:
    void stop() {
        {
            std::lock_guard lock(mutex_);
            stopping_ = true;
        }
        ready_.notify_all();
    }

    void worker(std::size_t lane) {
        std::unique_lock lock(mutex_);
        ++started_;
        done_.notify_one();
        std::size_t seen = 0;
        for (;;) {
            ready_.wait(lock, [&] { return stopping_ || seen != generation_; });
            if (stopping_) {
                return;
            }
            auto* work = work_;
            seen = generation_;
            lock.unlock();
            work->run_lane(lane);
            lock.lock();
            if (--remaining_ == 0) {
                done_.notify_one();
            }
        }
    }

    std::mutex mutex_;
    std::condition_variable ready_, done_;
    WorkItem* work_ = nullptr;
    std::size_t started_ = 0;
    std::size_t generation_ = 0;
    std::size_t remaining_ = 0;
    bool stopping_ = false;
    std::vector<std::jthread> workers_;
};

using PersistentPool = PersistentPoolFor<Work>;

template <typename WorkItem>
void fresh_pool(WorkItem& work) {
    std::vector<std::jthread> workers;
    workers.reserve(work.lanes.size());
    for (std::size_t lane = 0; lane < work.lanes.size(); ++lane) {
        workers.emplace_back([&work, lane] { work.run_lane(lane); });
    }
}

struct Baseline {
    Candidate candidate;
    std::string body;
    std::array<std::string, 2> references;
};

std::array<std::string, 2> reference_bytes(const Candidate& candidate) {
    const auto& refs = candidate.stages.back().stage.references;
    return {brep(refs[0]), brep(refs[1])};
}

void verify(const Work& work, const std::vector<Baseline>& baseline) {
    for (const auto& error : work.failures) {
        if (error) {
            std::rethrow_exception(error);
        }
    }
    for (std::size_t index = 0; index < work.results.size(); ++index) {
        const auto& actual = work.results[index];
        const auto& expected = baseline[index];
        if (actual.recomputed_count != features.size()
            || actual.witness != expected.candidate.witness
            || actual.cut_history != expected.candidate.cut_history
            || actual.fillet_history != expected.candidate.fillet_history
            || brep(actual.shape) != expected.body
            || reference_bytes(actual) != expected.references) {
            throw std::runtime_error("Pool geometry or named references differ at width " + std::to_string(41 + index));
        }
    }
}

struct Sample {
    double wall_ms;
    std::uint64_t cycles;
    std::vector<LaneSample> lanes;
};

Sample timed(const WorkOrder& order, std::size_t workers, PersistentPool* pool,
             const std::vector<Baseline>& baseline) {
    Work work(order, workers);
    auto starting_cycles = process_cycles();
    auto started = Clock::now();
    if (pool) {
        pool->execute(work);
    } else {
        fresh_pool(work);
    }
    auto elapsed = Clock::now() - started;
    auto cycles = process_cycles() - starting_cycles;
    verify(work, baseline);
    return {millis(elapsed), cycles, std::move(work.lanes)};
}

void print_sample(const Sample& sample) {
    std::cout << "{\"wall_ms\":" << sample.wall_ms << ",\"process_cycles\":" << sample.cycles << ",\"lanes\":[";
    for (std::size_t i = 0; i < sample.lanes.size(); ++i) {
        const auto& item = sample.lanes[i];
        std::cout << (i ? "," : "") << "{\"cycles\":" << item.cycles << ",\"work_ms\":" << item.work_ms
                  << ",\"jobs\":" << item.jobs << '}';
    }
    std::cout << "]}";
}

void export_baseline(const std::vector<Baseline>& baseline, const std::filesystem::path& directory) {
    std::filesystem::create_directories(directory);
    for (std::size_t index = 0; index < baseline.size(); ++index) {
        auto width = std::to_string(index + 41);
        for (const auto& [suffix, bytes] : std::array{
                 std::pair{"", &baseline[index].body},
                 std::pair{"-face", &baseline[index].references[0]},
                 std::pair{"-edge", &baseline[index].references[1]}}) {
            auto path = directory / (width + suffix + ".brep");
            std::ofstream output(path, std::ios::binary);
            output.write(bytes->data(), bytes->size());
            if (!output) {
                throw std::runtime_error("Cannot write pool reference baseline " + path.string());
            }
        }
    }
}

#endif

int run(int argc, char** argv, const std::string& allocator) {
#ifdef _WIN32
    int trials = argc > 2 ? std::stoi(argv[2]) : 16;
    if (trials < 1 || argc > 4) {
        throw std::runtime_error("Usage: opus_native_threads --pool-probe [positive trials] [B-rep directory]");
    }
    constexpr std::array<std::size_t, 3> sizes{8, 32, 128};
    constexpr std::array<std::size_t, 2> workers{1, 8};
    std::vector<Baseline> baseline;
    baseline.reserve(sizes.back());
    for (std::size_t index = 0; index < sizes.back(); ++index) {
        auto exact = evaluate_candidate(index);
        auto witness = brep(exact.shape);
        auto references = reference_bytes(exact);
        baseline.push_back({std::move(exact), std::move(witness), std::move(references)});
    }
    if (argc == 4) {
        export_baseline(baseline, argv[3]);
    }

    auto beginning = Clock::now();
    PersistentPool one(workers[0]);
    auto one_start_ms = millis(Clock::now() - beginning);
    beginning = Clock::now();
    PersistentPool eight(workers[1]);
    auto eight_start_ms = millis(Clock::now() - beginning);
    std::array<PersistentPool*, workers.size()> pools{&one, &eight};
    std::array<WorkOrder, sizes.size()> orders;
    for (std::size_t i = 0; i < sizes.size(); ++i) {
        orders[i].resize(sizes[i]);
        std::iota(orders[i].begin(), orders[i].end(), 0);
        for (std::size_t lane = 0; lane < workers.size(); ++lane) {
            timed(orders[i], workers[lane], nullptr, baseline);
            timed(orders[i], workers[lane], pools[lane], baseline);
        }
    }

    std::cout << std::boolalpha << std::setprecision(std::numeric_limits<double>::max_digits10)
              << "{\"occt_sdk\":\"" << OCC_VERSION_COMPLETE << "\",\"trials\":" << trials
              << ",\"allocator\":" << allocator << ",\"pool_startup_ms\":{\"1\":" << one_start_ms
              << ",\"8\":" << eight_start_ms << "},\"pairs\":[\n";
    std::mt19937 random(1729);
    std::array<std::size_t, sizes.size() * workers.size()> sequence;
    std::iota(sequence.begin(), sequence.end(), 0);
    for (int trial = 0; trial < trials; ++trial) {
        for (auto& order : orders) {
            std::shuffle(order.begin(), order.end(), random);
        }
        std::shuffle(sequence.begin(), sequence.end(), random);
        for (std::size_t position = 0; position < sequence.size(); ++position) {
            auto condition = sequence[position];
            auto model = condition / workers.size();
            auto mode = condition % workers.size();
            const auto& order = orders[model];
            auto persistent_first = (static_cast<std::size_t>(trial) + condition) % 2 != 0;
            auto first = timed(order, workers[mode], persistent_first ? pools[mode] : nullptr, baseline);
            auto second = timed(order, workers[mode], persistent_first ? nullptr : pools[mode], baseline);
            if (trial || position) {
                std::cout << ",\n";
            }
            std::cout << "{\"block\":" << trial + 1 << ",\"position\":" << position + 1
                      << ",\"bodies\":" << sizes[model] << ",\"workers\":" << workers[mode]
                      << ",\"first\":\"" << (persistent_first ? "persistent" : "fresh") << "\",\"order\":[";
            for (std::size_t i = 0; i < order.size(); ++i) {
                std::cout << (i ? "," : "") << order[i] + 41;
            }
            std::cout << "],\"fresh\":";
            print_sample(persistent_first ? second : first);
            std::cout << ",\"persistent\":";
            print_sample(persistent_first ? first : second);
            std::cout << '}';
        }
    }
    std::cout << "],\"brep_and_reference_parity\":true";
    json_runtime();
    std::cout << "\n}\n";
    return 0;
#else
    throw std::runtime_error("The pool diagnostic requires Windows per-thread and process cycle counters");
#endif
}
} // namespace opus_pool_probe
