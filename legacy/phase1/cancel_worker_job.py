"""A Windows Job Object for stopping just one owned worker and its children."""

import ctypes as C
from ctypes import wintypes as W
from functools import cache
from threading import Lock
from time import perf_counter_ns

from .allocator_settings import _ExtendedLimit, _job_api


@cache
def _api():
    kernel = _job_api()
    for name, result, arguments in (
        ('OpenProcess', W.HANDLE, (W.DWORD, W.BOOL, W.DWORD)),
        ('AssignProcessToJobObject', W.BOOL, (W.HANDLE, W.HANDLE)),
        ('IsProcessInJob', W.BOOL, (W.HANDLE, W.HANDLE, C.POINTER(W.BOOL))),
        ('TerminateJobObject', W.BOOL, (W.HANDLE, W.UINT)),
        ('GetProcessTimes', W.BOOL, (W.HANDLE, *([C.POINTER(W.FILETIME)] * 4))),
        ('GetSystemTimePreciseAsFileTime', None, (C.POINTER(W.FILETIME),)),
    ):
        function = getattr(kernel, name)
        function.argtypes, function.restype = arguments, result
    return kernel


def _filetime_ticks(value):
    return (value.dwHighDateTime << 32) | value.dwLowDateTime


def _clock_bounds(sample):
    before, ticks, after = sample
    utc_ns = ticks * 100
    return before - utc_ns, after - utc_ns


_WAIT_IMPORT_LOCK = Lock()


@cache
def _wait_functions():
    with _WAIT_IMPORT_LOCK:
        try:
            from .native_cancel import load_bridge
            bridge = load_bridge()
        except (ImportError, OSError):
            bridge = None
        return tuple(getattr(bridge, name, None) for name in ('observe_process_wait',
                     'poll_process_exit_before_signal', 'terminate_and_observe_process_wait'))


def _qpc_ns(ticks, frequency):
    return ticks * 1_000_000_000 // frequency


def _wait_receipt(before, after, values):
    frequency, start, returned, gil, status, raised = values
    start_ns, return_ns, gil_ns = (_qpc_ns(ticks, frequency) for ticks in (start, returned, gil))
    return {'worker_wait_native_started_ns': start_ns, 'worker_wait_native_returned_ns': return_ns,
            'worker_wait_native_gil_ns': gil_ns, 'worker_wait_native_python_returned_ns': after,
            'worker_wait_native_status': status, 'worker_wait_native_above_normal_applied': bool(raised),
            'worker_wait_native_clock_aligned': before <= start_ns <= return_ns <= gil_ns <= after,
            'worker_wait_native_qpc_frequency': frequency}


class WorkerStopJob:
    def __init__(self, pid, shared_guard=None):
        self.api = api = _api()
        self.process_handle = None
        self.handle = api.CreateJobObjectW(None, None)
        if not self.handle:
            raise C.WinError(C.get_last_error())
        try:
            limits = _ExtendedLimit()
            limits.basic.flags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            if not api.SetInformationJobObject(self.handle, 9, C.byref(limits), C.sizeof(limits)):
                raise C.WinError(C.get_last_error())
            rights = 0x100000 | 0x1000 | 0x0100 | 0x0001  # synchronize, query, assign, terminate
            process = self.process_handle = api.OpenProcess(rights, False, pid)
            if not process:
                raise C.WinError(C.get_last_error())
            if shared_guard is not None:
                assigned = W.BOOL()
                if not api.IsProcessInJob(process, shared_guard.handle, C.byref(assigned)):
                    raise C.WinError(C.get_last_error())
                if not assigned:
                    raise RuntimeError('De rekenworker ontbreekt in het gedeelde commitbudget')
            if not api.AssignProcessToJobObject(self.handle, process):
                raise C.WinError(C.get_last_error())
            self._wait_native, self._poll_native, self._stop_wait_native = _wait_functions()
        except BaseException:
            self.close()
            raise

    def terminate(self):
        if not self.handle or not self.api.TerminateJobObject(self.handle, 0x4F50):
            raise C.WinError(C.get_last_error())

    def wait_observed(self, *, above_normal=False, timeout_ms=0xFFFFFFFF):
        """Observe an owned process signal inside the native wait, before Python resumes."""
        if self._wait_native is None:
            return None
        before = perf_counter_ns()
        values = self._wait_native(self.process_handle, timeout_ms, above_normal)
        return _wait_receipt(before, perf_counter_ns(), values)

    def terminate_and_wait_observed(self, *, timeout_ms=0xFFFFFFFF):
        """Stop the private job and wait on its process without an intervening GIL acquisition."""
        if self._stop_wait_native is None:
            return None
        before = perf_counter_ns()
        frequency, command, returned, *values = self._stop_wait_native(self.handle, self.process_handle, timeout_ms)
        after = perf_counter_ns()
        record = _wait_receipt(before, after, (frequency, *values))
        command_ns, returned_ns = (_qpc_ns(ticks, frequency) for ticks in (command, returned))
        record['worker_stop_native_command_started_ns'] = command_ns
        record['worker_stop_native_command_returned_ns'] = returned_ns
        record['worker_wait_native_clock_aligned'] &= before <= command_ns <= returned_ns <= record['worker_wait_native_started_ns']
        return record

    def poll_exit_before_signal(self, *, timeout_ms=5000):
        """Diagnostic-only observer, from a separate thread sharing this owned handle."""
        if self._poll_native is None:
            return None
        frequency, signaled, first_filetime, first, last, checks, unsignaled, last_filetime, final = self._poll_native(
            self.process_handle, timeout_ms)
        return {'poll_signal_observed_ns': _qpc_ns(signaled, frequency) if signaled else None,
                'poll_first_stamped_unsignaled_filetime_100ns': first_filetime or None,
                'poll_last_stamped_unsignaled_filetime_100ns': last_filetime or None,
                'poll_signaled_exit_filetime_100ns': final or None,
                'poll_proves_exit_stamp_before_signal': bool(final and final in (first_filetime, last_filetime)),
                'poll_first_stamped_unsignaled_ns': _qpc_ns(first, frequency) if unsignaled else None,
                'poll_last_stamped_unsignaled_ns': _qpc_ns(last, frequency) if unsignaled else None,
                'poll_checks': checks, 'poll_stamped_unsignaled_checks': unsignaled,
                'poll_qpc_frequency': frequency}

    def clock_sample(self):
        """Take a bracketed sample of UTC FILETIME against the QPC clock."""
        utc = W.FILETIME()
        before = perf_counter_ns()
        self.api.GetSystemTimePreciseAsFileTime(C.byref(utc))
        after = perf_counter_ns()
        return before, _filetime_ticks(utc), after

    def exit_receipt(self, before, wait_returned_ns, alive_ns=None):
        """Read Windows exit time after the owned process has already been joined."""
        created, exited, kernel, user = (W.FILETIME() for _ in range(4))
        if not self.api.GetProcessTimes(self.process_handle, C.byref(created), C.byref(exited),
                                        C.byref(kernel), C.byref(user)):
            raise C.WinError(C.get_last_error())
        after = self.clock_sample()
        offsets = [_clock_bounds(sample) for sample in (before, after) if sample is not None]
        # The envelope preserves observed drift and call bracketing. The exact
        # precision of the kernel's exit timestamp is a separate uncertainty.
        offset_low = min(pair[0] for pair in offsets)
        offset_high = max(pair[1] for pair in offsets)
        ticks = _filetime_ticks(exited)
        lower, upper = ticks * 100 + offset_low - 100, ticks * 100 + offset_high + 100
        midpoint = (lower + upper) // 2
        plausible = (bool(ticks) and lower <= wait_returned_ns and (alive_ns is None or upper >= alive_ns))
        return {'worker_exit_filetime_100ns': ticks,
                'worker_exit_qpc_estimate_ns': midpoint if ticks else None,
                'worker_exit_qpc_bounds_ns': (lower, upper) if ticks else None,
                'worker_exit_clock_uncertainty_ns': max(midpoint - lower, upper - midpoint),
                'worker_exit_clock_samples': {'before': before, 'after': after},
                'worker_exit_clock_estimate_plausible': plausible}

    def close(self):
        if self.handle:
            self.api.CloseHandle(self.handle)
            self.handle = None
        if self.process_handle:
            self.api.CloseHandle(self.process_handle)
            self.process_handle = None
