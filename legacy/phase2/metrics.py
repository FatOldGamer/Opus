"""Windows process commit and WDDM video-memory measurements."""

import ctypes as C
from ctypes import wintypes as W
import os
from uuid import UUID


class _Memory(C.Structure):
    _fields_ = [('size', W.DWORD), ('faults', W.DWORD), *[(name, C.c_size_t) for name in (
        'peak_working_set', 'working_set', 'peak_paged_pool', 'paged_pool',
        'peak_nonpaged_pool', 'nonpaged_pool', 'commit', 'peak_commit', 'private_usage',
    )]]


class ProcessMemory:
    def __init__(self, *pids):
        self._handles = {}
        self.samples = 0
        self.maximum = 0
        self.individual_peaks = {}
        self._kernel = C.WinDLL('kernel32', use_last_error=True)
        kernel = self._kernel
        kernel.OpenProcess.argtypes = (W.DWORD, W.BOOL, W.DWORD)
        kernel.OpenProcess.restype = W.HANDLE
        kernel.CloseHandle.argtypes = (W.HANDLE,)
        kernel.CloseHandle.restype = W.BOOL
        kernel.K32GetProcessMemoryInfo.argtypes = (W.HANDLE, C.POINTER(_Memory), W.DWORD)
        kernel.K32GetProcessMemoryInfo.restype = W.BOOL
        try:
            for pid in {os.getpid(), *pids}:
                self.add(pid)
        except BaseException:
            self.close()
            raise

    def add(self, pid):
        if pid not in self._handles:
            handle = self._kernel.OpenProcess(0x1000, False, pid)
            if not handle:
                raise C.WinError(C.get_last_error())
            self._handles[pid] = handle

    def sample(self):
        usage = 0
        for pid, handle in self._handles.items():
            info = _Memory(size=C.sizeof(_Memory))
            if not self._kernel.K32GetProcessMemoryInfo(handle, C.byref(info), info.size):
                raise C.WinError(C.get_last_error())
            usage += info.private_usage
            self.individual_peaks[pid] = max(self.individual_peaks.get(pid, 0), info.peak_commit)
        self.samples += 1
        self.maximum = max(self.maximum, usage)
        return usage

    def report(self):
        return {'scope': 'private commit, exact worker and visual process where present',
                'samples': self.samples, 'peak_sampled_bytes': self.maximum,
                'sum_of_individual_peaks_upper_bound_bytes': sum(self.individual_peaks.values()),
                'per_process_peak_bytes': self.individual_peaks.copy()}

    def close(self):
        for handle in self._handles.values():
            self._kernel.CloseHandle(handle)
        self._handles.clear()


class _GUID(C.Structure):
    _fields_ = [('a', C.c_uint32), ('b', C.c_uint16), ('c', C.c_uint16), ('d', C.c_ubyte * 8)]


class _LUID(C.Structure):
    _fields_ = [('low', W.DWORD), ('high', W.LONG)]


class _Adapter(C.Structure):
    _fields_ = [('description', C.c_wchar * 128), ('vendor', C.c_uint), ('device', C.c_uint),
                ('subsystem', C.c_uint), ('revision', C.c_uint), ('dedicated_video', C.c_size_t),
                ('dedicated_system', C.c_size_t), ('shared_system', C.c_size_t), ('luid', _LUID),
                ('flags', C.c_uint)]


class _Budget(C.Structure):
    _fields_ = [('budget', C.c_uint64), ('usage', C.c_uint64),
                ('available_for_reservation', C.c_uint64), ('reservation', C.c_uint64)]


def _guid(value):
    return _GUID.from_buffer_copy(UUID(value).bytes_le)


def _call(instance, index, result, arguments, *values):
    table = C.cast(instance, C.POINTER(C.POINTER(C.c_void_p))).contents
    method = C.WINFUNCTYPE(result, C.c_void_p, *arguments)(table[index])
    return method(instance, *values)


def _release(instance):
    if instance:
        _call(instance, 2, W.ULONG, ())


class VideoBudget:
    """Compare process-wide residency with the local budget of the GL renderer's adapter."""

    def __init__(self, renderer):
        self.adapter = C.c_void_p()
        self.description = None
        self.raw = []
        self.reason = ''
        self._select(str(renderer).lower())

    def _select(self, renderer):
        if not renderer or any(name in renderer for name in ('software', 'gdi generic', 'llvmpipe')):
            self.reason = 'Geen gematchte hardwareadapter voor de gemeten renderer'
            return
        create = C.WinDLL('dxgi').CreateDXGIFactory1
        create.argtypes = (C.POINTER(_GUID), C.POINTER(C.c_void_p))
        create.restype = W.LONG
        factory = C.c_void_p()
        iid = _guid('770aae78-f26f-4dba-a829-253c83d1b387')
        if create(C.byref(iid), C.byref(factory)) < 0:
            self.reason = 'DXGI factory niet beschikbaar'
            return
        try:
            for number in range(16):
                adapter = C.c_void_p()
                if _call(factory, 12, W.LONG, (C.c_uint, C.POINTER(C.c_void_p)), number, C.byref(adapter)) < 0:
                    break
                try:
                    desc = _Adapter()
                    if _call(adapter, 10, W.LONG, (C.POINTER(_Adapter),), C.byref(desc)) < 0 or desc.flags & 2:
                        continue
                    name = desc.description.lower()
                    if name in renderer or renderer in name:
                        iid3 = _guid('645967a4-1392-4310-a798-8053ce3e93fd')
                        status = _call(adapter, 0, W.LONG, (C.POINTER(_GUID), C.POINTER(C.c_void_p)),
                                       C.byref(iid3), C.byref(self.adapter))
                        if status >= 0:
                            self.description = desc.description
                            return
                finally:
                    _release(adapter)
        finally:
            _release(factory)
        self.reason = 'Geen DXGI-adapter met dezelfde naam als de GL-renderer'

    def sample(self):
        if not self.adapter:
            return None
        memory = _Budget()
        if _call(self.adapter, 14, W.LONG, (C.c_uint, C.c_uint, C.POINTER(_Budget)),
                 0, 0, C.byref(memory)) < 0 or not memory.budget:
            self.reason = 'DXGI meldde geen lokale videogeheugenbegroting'
            return None
        sample = {'budget_bytes': memory.budget, 'current_usage_bytes': memory.usage,
                  'fraction': memory.usage / memory.budget}
        self.raw.append(sample)
        return sample

    def report(self):
        peak = max(self.raw, key=lambda item: item['fraction']) if self.raw else None
        return {'scope': 'DXGI local segment, renderer process', 'method': 'IDXGIAdapter3.QueryVideoMemoryInfo',
                'adapter': self.description, 'samples': len(self.raw), 'peak_fraction_sample': peak,
                'max_current_usage_bytes': max((x['current_usage_bytes'] for x in self.raw), default=None),
                'reason': self.reason}

    def close(self):
        _release(self.adapter)
        self.adapter = C.c_void_p()
