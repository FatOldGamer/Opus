#include "../rust_e3/kernel.cpp"

#include <BRep_Builder.hxx>
#include <OpusE6Analyzer.hxx>
#include <Standard_Version.hxx>
#include <mutex>
#include <type_traits>

static_assert(OCC_VERSION_HEX == 0x080001, "Rebuild and qualify the E6 validation for this OCCT version");

namespace {
enum Phase : std::size_t {
    extruding, copy_cut, cut_preparation, cutting, cut_validation, cut_history,
    copy_fillet, filleting, fillet_validation, fillet_history, observation, phase_count
};
constexpr std::size_t no_phase = phase_count;
struct Cancelled {};

struct Job {
    Job(std::size_t target, std::uint64_t trigger) : target(target), trigger(trigger) {}
    std::mutex guard;
    Control boolean;
    std::array<std::uint64_t, phase_count> starts{}, ends{}, checkpoints{};
    std::size_t phase = no_phase, request_phase = no_phase, target;
    std::atomic<std::uint64_t> start{0};
    std::atomic<std::uint64_t> cancel_signal{0}, validation_checks{0}, validation_observed{0};
    std::uint64_t end = 0, request = 0, trigger;
};

thread_local Job* validation_job = nullptr;

struct ValidationScope {
    explicit ValidationScope(Job& job) { validation_job = &job; }
    ~ValidationScope() { validation_job = nullptr; }
};

std::atomic<std::uint64_t> jobs_made{0}, jobs_dropped{0}, released_jobs{0};
std::array<std::atomic<std::uint64_t>, 4> acquired{}, released{};

struct ScopeLife {
    explicit ScopeLife(std::size_t type) : kind(type) { ++acquired[kind]; }
    ~ScopeLife() { ++released[kind]; }
    std::size_t kind;
};

void request_locked(Job& job, std::uint64_t tick) noexcept {
    job.request = tick;
    job.request_phase = job.phase;
    job.cancel_signal.store(tick, std::memory_order_release);
    if (job.phase == cutting) job.boolean.request.store(tick, std::memory_order_release);
}

void native_checkpoint(Job& job, std::size_t phase) {
    auto visit = ++job.checkpoints[phase];
    if (job.target == phase && job.trigger == visit) {
        std::lock_guard lock(job.guard);
        if (!job.request) request_locked(job, now());
    }
}

class CancellableBoolean final : public Message_ProgressIndicator {
public:
    explicit CancellableBoolean(Job& job) : job_(job) {}
protected:
    bool UserBreak() override {
        ++job_.boolean.checks;
        native_checkpoint(job_, cutting);
        if (!job_.boolean.request.load(std::memory_order_acquire)) return false;
        std::uint64_t empty = 0;
        job_.boolean.observed.compare_exchange_strong(empty, now());
        return true;
    }
    void Show(const Message_ProgressScope&, bool) override {}
private:
    Job& job_;
};

void check_validity(Job& job, const TopoDS_Shape& result) {
    ValidationScope scope(job);
    if (result.IsNull() || !OpusE6Analyzer(result).IsValid()) throw std::runtime_error("Invalid exact body");
}

template <typename Work>
auto run_phase(Job& job, Phase phase, Work work) -> decltype(work()) {
    {
        std::lock_guard lock(job.guard);
        auto tick = now();
        if (job.request) throw Cancelled{};
        job.phase = phase;
        job.starts[phase] = tick;
        if (phase == extruding) job.start.store(tick, std::memory_order_release);
        if (job.target == phase && !job.trigger) request_locked(job, tick);
    }
    auto done = [&] {
        std::lock_guard lock(job.guard);
        job.ends[phase] = now();
        if (job.request) throw Cancelled{};
        // Keep the last actual phase visible through the next entry/return boundary.
    };
    try {
        if constexpr (std::is_void_v<decltype(work())>) {
            work();
            done();
        } else {
            auto value = work();
            done();
            return value;
        }
    } catch (const Cancelled&) {
        std::lock_guard lock(job.guard);
        if (!job.ends[phase]) job.ends[phase] = now();
        throw;
    }
}

Stage staged_cut(Job& job, Stage& model, double width, double first, double last, bool is_small, History& evidence) {
    ScopeLife held(1);
    auto input = run_phase(job, copy_cut, [&] { return isolated(model); });
    NCollection_List<TopoDS_Shape> bodies, tools;
    ScopeLife active(2);
    BRepAlgoAPI_Cut operation;
    const auto squares = run_phase(job, cut_preparation, [&] {
        bodies.Append(input.shape);
        double total = 0;
        for (std::size_t i = 0; i < (is_small ? 1 : holes); ++i) {
            double radius = is_small ? 8. : i == 0 ? first : (i + 1 == holes ? last : 1.5);
            total += radius * radius;
            const auto x = is_small ? width / 3 : (i / 3 + .5) * width / 50;
            const auto y = is_small ? depth / 2 : (i % 3 + 1) * 20.;
            gp_Ax2 axis(gp_Pnt(x, y, height + 1), gp_Dir(0, 0, -1));
            tools.Append(BRepPrimAPI_MakeCylinder(axis, radius, height + 2).Shape());
        }
        operation.SetArguments(bodies);
        operation.SetTools(tools);
        operation.SetToFillHistory(true);
        operation.SetNonDestructive(true);
        operation.SetRunParallel(false);
        return total;
    });
    run_phase(job, cutting, [&] {
        occ::handle<Message_ProgressIndicator> progress = new CancellableBoolean(job);
        operation.Build(progress->Start());
        if (operation.HasError(STANDARD_TYPE(BOPAlgo_AlertUserBreak))) job.boolean.alert.store(1);
    });
    run_phase(job, cut_validation, [&] {
        if (!operation.IsDone() || operation.HasErrors()) throw std::runtime_error("Boolean failed");
        check_validity(job, operation.Shape());
        if (count(operation.Shape(), TopAbs_SOLID) != 1 || count(operation.Shape(), TopAbs_FACE) != (is_small ? 7 : holes + 6)
            || std::abs(volume(operation.Shape()) - (volume(input.shape) - std::numbers::pi * height * squares)) > 1e-6)
            throw std::runtime_error("Qualified hole cut changed the expected body");
    });
    return run_phase(job, cut_history, [&] {
        auto stage = follow(input, operation, evidence);
        if (std::any_of(stage.names.begin(), stage.names.end(), [](const auto& list) { return list.size() != 1; }))
            throw std::runtime_error("Qualified holes changed reference cardinality");
        return stage;
    });
}

Stage staged_fillet(Job& job, Stage& model, Witness& witness) {
    ScopeLife held(1);
    auto copy = run_phase(job, copy_fillet, [&] { return isolated(model); });
    ScopeLife active(3);
    BRepFilletAPI_MakeFillet operation(copy.shape);
    run_phase(job, filleting, [&] {
        operation.Add(fillet_radius, TopoDS::Edge(copy.names[14].front()));
        operation.Build();
    });
    run_phase(job, fillet_validation, [&] {
        if (!operation.IsDone()) throw std::runtime_error("Fillet failed");
        check_validity(job, operation.Shape());
    });
    auto result = run_phase(job, fillet_history, [&] { return follow(copy, operation, witness.fillet); });
    run_phase(job, observation, [&] { observe(result, witness); });
    return result;
}

struct DisposeBody {
    void operator()(void* pointer) const { if (pointer) opus_e3_drop(pointer); }
};

void* evaluate(Job& job, double width, double first, double last, bool is_small) {
    ScopeLife held(0);
    auto model = run_phase(job, extruding, [&] { return extrude(width); });
    Witness witness;
    model = staged_cut(job, model, width, first, last, is_small, witness.cut);
    model = staged_fillet(job, model, witness);
    return owned(std::move(model.shape), witness);
}
} // namespace

void opus_e6_validation_checkpoint() {
    if (!validation_job) return;
    ++validation_job->validation_checks;
    native_checkpoint(*validation_job, validation_job->phase);
    if (validation_job->cancel_signal.load(std::memory_order_acquire)) {
        validation_job->validation_observed.store(now(), std::memory_order_release);
        throw Cancelled{};
    }
}

E3 void* opus_e6_control(std::uint32_t target, std::uint64_t trigger) noexcept {
    try { auto* control = new Job(target, trigger); ++jobs_made; return control; }
    catch (...) { return nullptr; }
}

E3 void opus_e6_control_drop(void* pointer) noexcept {
    delete static_cast<Job*>(pointer);
    ++jobs_dropped;
}

E3 void opus_e6_state(void* pointer, std::uint64_t* out) noexcept {
    auto& job = *static_cast<Job*>(pointer);
    std::lock_guard lock(job.guard);
    out[0] = job.start.load(); out[1] = job.end; out[2] = job.request; out[3] = job.request_phase;
    out[4] = job.boolean.checks.load(); out[5] = job.boolean.observed.load(); out[6] = job.boolean.alert.load();
    std::copy(job.starts.begin(), job.starts.end(), out + 7);
    std::copy(job.ends.begin(), job.ends.end(), out + 7 + phase_count);
    out[7 + 2 * phase_count] = job.validation_checks.load();
    out[8 + 2 * phase_count] = job.validation_observed.load();
    std::copy(job.checkpoints.begin(), job.checkpoints.end(), out + 9 + 2 * phase_count);
}

E3 std::uint32_t opus_e6_build(double width, double first, double last, std::uint32_t is_small, void* pointer, void** output) noexcept {
    auto& job = *static_cast<Job*>(pointer);
    std::unique_ptr<void, DisposeBody> result;
    std::uint32_t status = 0;
    ++full_builds;
    try { result.reset(evaluate(job, width, first, last, is_small != 0)); }
    catch (const Cancelled&) { status = 1; }
    catch (const Standard_Failure& error) {
        std::fprintf(stderr, "E6 OCCT: %s\n", error.GetMessageString());
        status = 2;
    }
    catch (const std::exception& error) {
        std::fprintf(stderr, "E6 native: %s\n", error.what());
        status = 2;
    }
    catch (...) { status = 2; }
    {
        std::lock_guard lock(job.guard);
        if (job.request && status == 0) { result.reset(); status = 1; }
        if (status == 0) *output = result.release();
        job.end = now();
    }
    ++released_jobs;
    return status;
}

E3 void opus_e6_trim(std::uint64_t* out) noexcept {
    out[0] = opus_e3_private();
    if (Standard::GetAllocatorType() != Standard::AllocatorType::NATIVE) { out[2] = 1; return; }
    std::array<HANDLE, 128> heaps{};
    const auto count = GetProcessHeaps(static_cast<DWORD>(heaps.size()), heaps.data());
    out[1] = count;
    if (!count || count > heaps.size()) { out[2] = 1; return; }
    out[2] = 0;
    out[4] = 0;
    for (std::size_t i = 0; i < count; ++i) {
        SetLastError(ERROR_SUCCESS);
        if (HeapCompact(heaps[i], 0) == 0 && GetLastError() != ERROR_SUCCESS) ++out[2];
        HEAP_SUMMARY summary{sizeof(HEAP_SUMMARY)};
        if (!HeapSummary(heaps[i], 0, &summary)) continue;
        ++out[4];
        out[5] += summary.cbAllocated;
        out[6] += summary.cbCommitted;
        out[7] += summary.cbReserved;
        if (heaps[i] == GetProcessHeap()) {
            out[8] = summary.cbAllocated;
            out[9] = summary.cbCommitted;
            out[10] = summary.cbReserved;
        }
    }
    out[3] = opus_e3_private();
}

E3 std::uint64_t opus_e6_pin(std::uint32_t logical) noexcept {
    if (logical >= sizeof(DWORD_PTR) * 8) return UINT64_MAX;
    const auto mask = DWORD_PTR{1} << logical;
    if (!SetThreadAffinityMask(GetCurrentThread(), mask) || GetCurrentProcessorNumber() != logical)
        return UINT64_MAX;
    return mask;
}

E3 std::uint32_t opus_e6_validate_file(const char* path) noexcept {
    try {
        const auto read = [file = std::filesystem::u8path(path)] {
            TopoDS_Shape shape;
            std::ifstream input(file, std::ios::binary);
            BRepTools::Read(shape, input, BRep_Builder());
            if (shape.IsNull()) throw std::runtime_error("C4 body could not be decoded");
            return shape;
        };
        bool stock = BRepCheck_Analyzer(read()).IsValid();
        bool derived = OpusE6Analyzer(read()).IsValid();
        return (stock ? 1 : 0) | (derived ? 2 : 0);
    } catch (...) { return 4; }
}

E3 void opus_e6_lifetimes(std::uint64_t* out) noexcept {
    out[0] = jobs_made.load(); out[1] = jobs_dropped.load(); out[2] = released_jobs.load();
    for (std::size_t i = 0; i < acquired.size(); ++i) {
        out[3 + i * 2] = acquired[i].load();
        out[4 + i * 2] = released[i].load();
    }
}
