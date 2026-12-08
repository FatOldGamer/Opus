"""Observe an exact worker's Windows and Python startup boundaries."""

import ctypes as C
from ctypes import wintypes as W
from importlib import import_module
import sys
from time import perf_counter_ns, time_ns


_startup = None
_FILETIME_EPOCH_NS = 11_644_473_600_000_000_000


def _process_created_ns():
    api = C.WinDLL('kernel32', use_last_error=True)
    api.GetCurrentProcess.restype = W.HANDLE
    api.GetProcessTimes.argtypes = (W.HANDLE, *([C.POINTER(W.FILETIME)] * 4))
    api.GetProcessTimes.restype = W.BOOL
    created, stopped, kernel, user = (W.FILETIME() for _ in range(4))
    if not api.GetProcessTimes(api.GetCurrentProcess(), C.byref(created), C.byref(stopped),
                               C.byref(kernel), C.byref(user)):
        raise C.WinError(C.get_last_error())
    start = perf_counter_ns()
    wall = time_ns()
    end = perf_counter_ns()
    created_unix = (((created.dwHighDateTime << 32) | created.dwLowDateTime) * 100 - _FILETIME_EPOCH_NS)
    return (start + end) // 2 + created_unix - wall, end - start


def serve_observed(connection, threads, cpus, target_module, target_name, args, kwargs, *, startup_gate=None):
    global _startup
    entered = perf_counter_ns()
    created, uncertainty = _process_created_ns()
    if startup_gate is not None:
        startup_gate.wait()
    ocp_start = perf_counter_ns()
    preloaded = 'OCP' in sys.modules
    import_module('OCP')
    ocp_end = perf_counter_ns()
    target = getattr(import_module(target_module), target_name)
    _startup = {'process_created_ns': created, 'clock_calibration_uncertainty_ns': uncertainty,
                'interpreter_ready_ns': entered, 'ocp_import_start_ns': ocp_start,
                'ocp_import_end_ns': ocp_end, 'ocp_preloaded': preloaded,
                'worker_module_ready_ns': perf_counter_ns()}
    target(connection, threads, cpus, *args, **kwargs)


def startup_marks():
    return dict(_startup or ())
