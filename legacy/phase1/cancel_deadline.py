"""Wait for a Windows pipe message or a high-resolution relative deadline."""

import ctypes as C
from ctypes import wintypes as W
from functools import cache
from multiprocessing.connection import wait
from time import perf_counter_ns


@cache
def _api():
    api = C.WinDLL('kernel32', use_last_error=True)
    api.CreateWaitableTimerExW.argtypes = (W.LPVOID, W.LPCWSTR, W.DWORD, W.DWORD)
    api.CreateWaitableTimerExW.restype = W.HANDLE
    api.SetWaitableTimerEx.argtypes = (W.HANDLE, C.POINTER(C.c_int64), W.LONG, W.LPVOID,
                                      W.LPVOID, W.LPVOID, W.ULONG)
    api.SetWaitableTimerEx.restype = W.BOOL
    api.CloseHandle.argtypes = (W.HANDLE,)
    api.CloseHandle.restype = W.BOOL
    return api


class Deadline:
    def __init__(self):
        self.api = _api()
        # CREATE_WAITABLE_TIMER_HIGH_RESOLUTION, SYNCHRONIZE | TIMER_MODIFY_STATE.
        self.handle = self.api.CreateWaitableTimerExW(None, None, 0x2, 0x100002)
        if not self.handle:
            raise C.WinError(C.get_last_error())

    def ready(self, connection, until_ns):
        remaining_ns = until_ns - perf_counter_ns()
        if remaining_ns <= 0:
            return connection.poll(0)
        # Negative intervals are relative and expressed in 100 ns units.
        due = C.c_int64(-max(1, (remaining_ns + 99) // 100))
        if not self.api.SetWaitableTimerEx(self.handle, C.byref(due), 0, None, None, None, 0):
            raise C.WinError(C.get_last_error())
        return connection in wait([self.handle, connection])

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.api.CloseHandle(self.handle)
