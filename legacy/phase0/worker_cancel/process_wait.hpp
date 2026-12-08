#pragma once

#include <windows.h>
#include <cstdint>
#include <system_error>

namespace opus_wait {

inline auto win_error(DWORD error, const char* operation) {
    return std::system_error(static_cast<int>(error), std::system_category(), operation);
}

inline std::int64_t clock_ticks() {
    LARGE_INTEGER ticks;
    if (!QueryPerformanceCounter(&ticks)) throw win_error(GetLastError(), "QueryPerformanceCounter");
    return ticks.QuadPart;
}

inline std::int64_t clock_frequency() {
    LARGE_INTEGER frequency;
    if (!QueryPerformanceFrequency(&frequency)) throw win_error(GetLastError(), "QueryPerformanceFrequency");
    return frequency.QuadPart;
}

inline std::uint64_t exit_filetime(HANDLE process) {
    FILETIME creation{}, exit{}, kernel{}, user{};
    if (!GetProcessTimes(process, &creation, &exit, &kernel, &user)) {
        throw win_error(GetLastError(), "GetProcessTimes");
    }
    return (static_cast<std::uint64_t>(exit.dwHighDateTime) << 32) | exit.dwLowDateTime;
}

// Change only the priority of the calling stop thread, and only around its
// native wait. Reacquiring the Python GIL never runs at the test priority.
class WaitPriority {
public:
    explicit WaitPriority(bool above_normal) {
        if (!above_normal) return;
        thread_ = GetCurrentThread();
        previous_ = GetThreadPriority(thread_);
        if (previous_ == THREAD_PRIORITY_ERROR_RETURN) throw win_error(GetLastError(), "GetThreadPriority");
        if (previous_ >= THREAD_PRIORITY_ABOVE_NORMAL) return;
        if (!SetThreadPriority(thread_, THREAD_PRIORITY_ABOVE_NORMAL)) {
            throw win_error(GetLastError(), "SetThreadPriority(ABOVE_NORMAL)");
        }
        changed_ = true;
    }

    WaitPriority(const WaitPriority&) = delete;
    WaitPriority& operator=(const WaitPriority&) = delete;
    ~WaitPriority() { if (changed_) SetThreadPriority(thread_, previous_); }

    bool changed() const { return changed_; }
    void restore() {
        if (changed_ && !SetThreadPriority(thread_, previous_)) {
            throw win_error(GetLastError(), "SetThreadPriority(restore)");
        }
        changed_ = false;
    }

private:
    HANDLE thread_ = nullptr;
    int previous_ = THREAD_PRIORITY_NORMAL;
    bool changed_ = false;
};

inline constexpr unsigned stop_exit_code = 0x4F50;

struct StopObservation {
    std::int64_t begin, returned;
};

inline StopObservation terminate(HANDLE job) {
    const auto begin = clock_ticks();
    const BOOL stopped = TerminateJobObject(job, stop_exit_code);
    const auto error = stopped ? ERROR_SUCCESS : GetLastError();
    const auto returned = clock_ticks();
    if (!stopped) throw win_error(error, "TerminateJobObject");
    return {begin, returned};
}

struct WaitObservation {
    std::int64_t begin, returned;
    DWORD status;
    bool priority_changed;
};

inline WaitObservation wait(HANDLE process, DWORD timeout_ms, bool above_normal) {
    WaitPriority priority(above_normal);
    const auto begin = clock_ticks();
    const DWORD status = WaitForSingleObject(process, timeout_ms);
    const auto error = status == WAIT_FAILED ? GetLastError() : ERROR_SUCCESS;
    const auto returned = clock_ticks();
    const bool changed = priority.changed();
    priority.restore();
    if (error != ERROR_SUCCESS) throw win_error(error, "WaitForSingleObject");
    return {begin, returned, status, changed};
}

class PollTimer {
public:
    PollTimer()
        : timer_(CreateWaitableTimerExW(nullptr, nullptr, CREATE_WAITABLE_TIMER_HIGH_RESOLUTION,
                                       TIMER_MODIFY_STATE | SYNCHRONIZE)) {
        if (!timer_) throw win_error(GetLastError(), "CreateWaitableTimerExW");
    }
    PollTimer(const PollTimer&) = delete;
    PollTimer& operator=(const PollTimer&) = delete;
    ~PollTimer() { CloseHandle(timer_); }

    DWORD between_checks(HANDLE process) const {
        LARGE_INTEGER due;
        due.QuadPart = -10'000;  // 1 ms relative interval
        if (!SetWaitableTimer(timer_, &due, 0, nullptr, nullptr, FALSE)) {
            throw win_error(GetLastError(), "SetWaitableTimer");
        }
        const HANDLE handles[]{process, timer_};
        const auto status = WaitForMultipleObjects(2, handles, FALSE, INFINITE);
        if (status == WAIT_FAILED) throw win_error(GetLastError(), "WaitForMultipleObjects");
        return status;
    }

private:
    HANDLE timer_;
};

struct PollObservation {
    std::int64_t signal_observed = 0;
    std::uint64_t first_exit_filetime = 0, last_exit_filetime = 0, exit_filetime_after_signal = 0;
    std::int64_t first_unsignaled_call = 0, last_unsignaled_call = 0;
    unsigned checks = 0, stamped_unsignaled_checks = 0;
};

inline PollObservation poll_exit_before_signal(HANDLE process, unsigned timeout_ms, std::int64_t frequency) {
    PollTimer timer;
    const auto deadline = clock_ticks() + (frequency * timeout_ms) / 1000;
    PollObservation evidence;
    while (true) {
        // Preserve the order: first read FILETIME, then ask whether the same
        // owned process handle is currently signaled. It stays signaled once set.
        const auto filetime = exit_filetime(process);
        const auto checking = clock_ticks();
        const auto state = WaitForSingleObject(process, 0);
        if (state == WAIT_FAILED) throw win_error(GetLastError(), "WaitForSingleObject(0)");
        ++evidence.checks;
        if (state == WAIT_OBJECT_0) {
            evidence.signal_observed = clock_ticks();
            break;
        }
        if (state != WAIT_TIMEOUT) throw win_error(ERROR_INVALID_DATA, "Unexpected process wait state");
        if (filetime != 0) {
            if (evidence.stamped_unsignaled_checks++ == 0) {
                evidence.first_exit_filetime = filetime;
                evidence.first_unsignaled_call = checking;
            }
            evidence.last_exit_filetime = filetime;
            evidence.last_unsignaled_call = checking;
        }
        if (checking >= deadline) break;
        if (timer.between_checks(process) == WAIT_OBJECT_0) {
            evidence.signal_observed = clock_ticks();
            break;
        }
    }
    if (evidence.signal_observed != 0) evidence.exit_filetime_after_signal = exit_filetime(process);
    return evidence;
}

} // namespace opus_wait
