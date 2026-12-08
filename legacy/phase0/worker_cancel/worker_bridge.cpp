#ifndef NOMINMAX
#define NOMINMAX
#endif
#include <windows.h>
#include <psapi.h>

#include <BOPAlgo_Alerts.hxx>
#include <BRepAlgoAPI_Cut.hxx>
#include <Bnd_Box.hxx>
#include <GProp_GProps.hxx>
#include <Message_ProgressIndicator.hxx>
#include <OpusBRepBndLib.hxx>
#include <OpusBRepGProp.hxx>
#include <OpusE6Analyzer.hxx>
#include <Standard_Version.hxx>
#include <TopoDS_Shape.hxx>
#include <pybind11/pybind11.h>
#include <pybind11/stl.h>

#include <atomic>
#include <algorithm>
#include <array>
#include <chrono>
#include <cstdint>
#include <mutex>
#include <stdexcept>
#include <string>
#include <thread>

namespace py = pybind11;
static_assert(OCC_VERSION_HEX == 0x080001);
void opus_step_property_checkpoint();

namespace {
std::uint64_t now() {
    return std::chrono::duration_cast<std::chrono::nanoseconds>(
        std::chrono::steady_clock::now().time_since_epoch()).count();
}
}

#include "memory_probe.hpp"
#include "process_wait.hpp"

namespace {
class EventHandle {
public:
    explicit EventHandle(HANDLE value) : value_(value) {
        if (!value_) throw std::runtime_error("Cannot open a cancellation event");
    }
    EventHandle(const EventHandle&) = delete;
    EventHandle& operator=(const EventHandle&) = delete;
    ~EventHandle() { CloseHandle(value_); }
    HANDLE get() const { return value_; }
private:
    HANDLE value_;
};

struct NativeCancelled {};
enum class Outcome { invalid, ok, cancelled };
enum class Signal { active, requested, failed };

class EventToken {
public:
    explicit EventToken(const std::wstring& name)
        : request_(OpenEventW(SYNCHRONIZE, FALSE, name.c_str())),
          stop_(CreateEventW(nullptr, TRUE, FALSE, nullptr)) {
        const auto initial = WaitForSingleObject(request_.get(), 0);
        if (initial == WAIT_OBJECT_0) signal_.store(Signal::requested, std::memory_order_relaxed);
        else if (initial != WAIT_TIMEOUT) throw std::runtime_error("Cannot inspect the cancellation event");
        watcher_ = std::thread([this] {
            const HANDLE waits[]{request_.get(), stop_.get()};
            const auto outcome = WaitForMultipleObjects(2, waits, FALSE, INFINITE);
            if (outcome != WAIT_OBJECT_0 + 1) {
                signal_.store(outcome == WAIT_OBJECT_0 ? Signal::requested : Signal::failed, std::memory_order_release);
            }
        });
    }
    EventToken(const EventToken&) = delete;
    EventToken& operator=(const EventToken&) = delete;
    ~EventToken() { close(); }

    void close() {
        if (!watcher_.joinable()) return;
        if (!SetEvent(stop_.get())) std::terminate();
        watcher_.join();
    }

    bool requested() const {
        const auto value = signal_.load(std::memory_order_acquire);
        if (value == Signal::failed) throw std::runtime_error("Worker could not wait for cancellation");
        return value == Signal::requested;
    }

    void observed(std::uint32_t phase) const {
        std::uint32_t vacant = 0;
        if (phase_.compare_exchange_strong(vacant, phase, std::memory_order_relaxed)) {
            ns_.store(now(), std::memory_order_release);
        }
    }

    py::tuple observation() const {
        auto ns = ns_.load(std::memory_order_acquire);
        return py::make_tuple(ns ? phase_.load(std::memory_order_relaxed) : 0, ns);
    }

private:
    EventHandle request_;
    EventHandle stop_;
    std::atomic<Signal> signal_{Signal::active};
    mutable std::atomic<std::uint32_t> phase_{0};
    mutable std::atomic<std::uint64_t> ns_{0};
    std::thread watcher_;
};

class BooleanProgress final : public Message_ProgressIndicator {
public:
    explicit BooleanProgress(const EventToken& token, std::uint32_t phase = 1)
        : token_(token), phase_(phase) {}
protected:
    bool UserBreak() override {
        if (!token_.requested()) return false;
        token_.observed(phase_);
        return true;
    }
    void Show(const Message_ProgressScope&, bool) override {}
private:
    const EventToken& token_;
    std::uint32_t phase_;
};

class StepProgress {
public:
    explicit StepProgress(const EventToken& token) : progress_(new BooleanProgress(token, 3)) {}
    Message_ProgressRange range() { return progress_->Start(); }
private:
    occ::handle<Message_ProgressIndicator> progress_;
};

thread_local const EventToken* checkpoint_token = nullptr;

class CheckpointScope {
public:
    explicit CheckpointScope(const EventToken& token) {
        if (checkpoint_token) throw std::runtime_error("Nested native checkpoint scope");
        checkpoint_token = &token;
    }
    ~CheckpointScope() { checkpoint_token = nullptr; }
};

Outcome validate(const EventToken& token, const TopoDS_Shape& shape) {
    py::gil_scoped_release release;
    if (token.requested()) return Outcome::cancelled;
    CheckpointScope scope(token);
    try {
        const auto valid = !shape.IsNull() && OpusE6Analyzer(shape).IsValid();
        if (token.requested()) return Outcome::cancelled;
        return valid ? Outcome::ok : Outcome::invalid;
    } catch (const NativeCancelled&) {
        return Outcome::cancelled;
    }
}

template <typename Calculate>
py::object step_property(const EventToken& token, Calculate calculate) {
    try {
        auto value = [&] {
            py::gil_scoped_release release;
            CheckpointScope scope(token);
            opus_step_property_checkpoint();
            auto result = calculate();
            opus_step_property_checkpoint();
            return result;
        }();
        return py::cast(value);
    } catch (const NativeCancelled&) {
        return py::none();
    }
}

Outcome build_cut(const EventToken& token, BRepAlgoAPI_Cut& cut) {
    py::gil_scoped_release release;
    if (token.requested()) return Outcome::cancelled;
    occ::handle<Message_ProgressIndicator> progress = new BooleanProgress(token);
    cut.Build(progress->Start());
    if (token.requested()) return Outcome::cancelled;
    if (cut.HasError(STANDARD_TYPE(BOPAlgo_AlertUserBreak)))
        throw std::runtime_error("OCCT reported an unsolicited UserBreak");
    return Outcome::ok;
}

std::uint64_t private_commit() {
    PROCESS_MEMORY_COUNTERS_EX counters{};
    counters.cb = sizeof(counters);
    if (!K32GetProcessMemoryInfo(GetCurrentProcess(), reinterpret_cast<PROCESS_MEMORY_COUNTERS*>(&counters),
                                sizeof(counters))) throw std::runtime_error("Cannot sample process memory");
    return counters.PrivateUsage;
}

py::tuple memory_sample(bool regions) {
    static bool has_stack = false;
    if (!has_stack) {
        e7_memory::register_stack();
        has_stack = true;
    }
    const auto before = private_commit();
    std::array<HANDLE, 128> heaps{};
    auto count = GetProcessHeaps(static_cast<DWORD>(heaps.size()), heaps.data());
    if (!count || count > heaps.size()) throw std::runtime_error("Cannot enumerate worker heaps");
    std::uint64_t live = 0, committed = 0, default_commit = 0;
    unsigned summaries = 0;
    for (unsigned index = 0; index < count; ++index) {
        HEAP_SUMMARY heap{sizeof(HEAP_SUMMARY)};
        if (!HeapSummary(heaps[index], 0, &heap)) continue;
        ++summaries;
        live += heap.cbAllocated;
        committed += heap.cbCommitted;
        if (heaps[index] == GetProcessHeap()) default_commit = heap.cbCommitted;
    }
    std::int64_t delta[14]{};
    if (regions) e7_memory::record(delta);
    auto details = py::tuple(14);
    for (unsigned i = 0; i < 14; ++i) details[i] = delta[i];
    return py::make_tuple(GetCurrentProcessId(), private_commit(), live, committed, default_commit,
                          summaries, count, before, now(), details);
}
} // namespace

void opus_e6_validation_checkpoint() {
    if (checkpoint_token && checkpoint_token->requested()) {
        checkpoint_token->observed(2);
        throw NativeCancelled{};
    }
}

void opus_step_property_checkpoint() {
    if (checkpoint_token && checkpoint_token->requested()) {
        checkpoint_token->observed(4);
        throw NativeCancelled{};
    }
}

PYBIND11_MODULE(_opus_cancellable_validation, module) {
    module.attr("policy") = "occt-8.0.1-opus-e6-native-cancel-v1";
    py::enum_<Outcome>(module, "Outcome")
        .value("invalid", Outcome::invalid)
        .value("ok", Outcome::ok)
        .value("cancelled", Outcome::cancelled);
    py::class_<EventToken>(module, "Token")
        .def(py::init<const std::wstring&>())
        .def("requested", &EventToken::requested)
        .def("observation", &EventToken::observation)
        .def("close", &EventToken::close, py::call_guard<py::gil_scoped_release>());
    py::class_<StepProgress>(module, "StepProgress")
        .def(py::init<const EventToken&>(), py::keep_alive<1, 2>())
        .def("range", &StepProgress::range, py::keep_alive<0, 1>());
    module.def("validate", &validate);
    module.def("build_cut", &build_cut);
    module.def("step_bounds", [](const EventToken& token, const TopoDS_Shape& shape) {
        return step_property(token, [&] {
            Bnd_Box box;
            OpusBRepBndLib::AddOptimal(shape, box, false, false);
            const auto low = box.CornerMin(), high = box.CornerMax();
            return std::array{low.X(), low.Y(), low.Z(), high.X(), high.Y(), high.Z()};
        });
    });
    module.def("step_volume", [](const EventToken& token, const TopoDS_Shape& shape) {
        return step_property(token, [&] {
            GProp_GProps properties;
            OpusBRepGProp::VolumeProperties(shape, properties);
            return properties.Mass();
        });
    });
    module.def("step_area", [](const EventToken& token, const TopoDS_Shape& shape) {
        return step_property(token, [&] {
            GProp_GProps properties;
            OpusBRepGProp::SurfaceProperties(shape, properties);
            return properties.Mass();
        });
    });
    module.def("observe_process_wait", [](std::uintptr_t handle, unsigned timeout_ms, bool above_normal) {
        const auto frequency = opus_wait::clock_frequency();
        opus_wait::WaitObservation observed;
        {
            py::gil_scoped_release release;
            observed = opus_wait::wait(reinterpret_cast<HANDLE>(handle), timeout_ms, above_normal);
        }
        const auto gil_reacquired = opus_wait::clock_ticks();
        return py::make_tuple(frequency, observed.begin, observed.returned, gil_reacquired,
                              observed.status, observed.priority_changed);
    });
    module.def("terminate_and_observe_process_wait", [](std::uintptr_t job, std::uintptr_t process,
                                                         unsigned timeout_ms) {
        const auto frequency = opus_wait::clock_frequency();
        opus_wait::StopObservation stopped;
        opus_wait::WaitObservation observed;
        {
            py::gil_scoped_release release;
            stopped = opus_wait::terminate(reinterpret_cast<HANDLE>(job));
            observed = opus_wait::wait(reinterpret_cast<HANDLE>(process), timeout_ms, false);
        }
        const auto gil_reacquired = opus_wait::clock_ticks();
        return py::make_tuple(frequency, stopped.begin, stopped.returned, observed.begin, observed.returned,
                              gil_reacquired, observed.status, observed.priority_changed);
    });
    module.def("poll_process_exit_before_signal", [](std::uintptr_t handle, unsigned timeout_ms) {
        if (timeout_ms == 0 || timeout_ms > 60'000) throw std::invalid_argument("Invalid watcher duration");
        const auto frequency = opus_wait::clock_frequency();
        opus_wait::PollObservation observed;
        {
            py::gil_scoped_release release;
            observed = opus_wait::poll_exit_before_signal(reinterpret_cast<HANDLE>(handle), timeout_ms, frequency);
        }
        return py::make_tuple(frequency, observed.signal_observed, observed.first_exit_filetime,
                              observed.first_unsignaled_call, observed.last_unsignaled_call,
                              observed.checks, observed.stamped_unsignaled_checks,
                              observed.last_exit_filetime, observed.exit_filetime_after_signal);
    });
    module.def("plain_validate", [](const TopoDS_Shape& shape) {
        py::gil_scoped_release release;
        return !shape.IsNull() && OpusE6Analyzer(shape).IsValid();
    });
    module.def("memory_sample", &memory_sample, py::arg("regions") = true);
    module.def("memory_positive_control", [] {
        std::array<std::int64_t, 28> evidence{};
        const auto ran = e7_memory::control(evidence.data());
        return py::make_tuple(ran, evidence[13], evidence[6], evidence[27], evidence[19]);
    });
    module.def("block_positive_control", [](unsigned ms) {
        if (!ms || ms > 500) throw std::invalid_argument("Invalid positive control duration");
        py::gil_scoped_release release;
        std::this_thread::sleep_for(std::chrono::milliseconds(ms));
    });
}
