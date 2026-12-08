"""Conservative per-model forecasts for an optional Windows job commit cap."""

from contextlib import contextmanager
import ctypes as C
from ctypes import wintypes as W
from threading import Condition
from time import monotonic, perf_counter_ns

from .allocator_settings import MIB


class CommitAdmissionDenied(Exception):
    """The planner could not reserve the estimated commit before dispatch."""


class CommitAdmissionCancelled(Exception):
    """The owning revision or pool withdrew a pending reservation."""


class _MemoryCounters(C.Structure):
    _fields_ = [('size', W.DWORD), ('faults', W.DWORD), ('values', C.c_size_t * 8), ('private', C.c_size_t)]


def _process_memory_reader():
    api = C.WinDLL('kernel32', use_last_error=True)
    open_process = api.OpenProcess
    open_process.argtypes = (W.DWORD, W.BOOL, W.DWORD)
    open_process.restype = W.HANDLE
    close_process = api.CloseHandle
    close_process.argtypes = (W.HANDLE,)
    close_process.restype = W.BOOL
    read = api.K32GetProcessMemoryInfo
    read.argtypes = (W.HANDLE, C.POINTER(_MemoryCounters), W.DWORD)
    read.restype = W.BOOL

    def private_bytes(pid):
        handle = open_process(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            raise C.WinError(C.get_last_error())
        try:
            counters = _MemoryCounters()
            counters.size = C.sizeof(counters)
            if not read(handle, C.byref(counters), counters.size):
                raise C.WinError(C.get_last_error())
            return counters.private
        finally:
            close_process(handle)

    return private_bytes


def forecast_bytes(payload):
    """Estimate additional commit from the immutable snapshot's work items.

    Base allowance and slopes are qualification parameters, not limits on a
    model's exact B-rep size. Invalid inputs retain their normal evaluator error.
    """
    from .model import Document, ModelError, Parameters

    document = payload if isinstance(payload, Document) else getattr(payload, 'document', None)
    if not isinstance(document, Document):
        return 64 * MIB

    sketch = document.sketch
    entities = len(sketch.points) + len(sketch.lines) + len(sketch.circles) + len(sketch.constraints)
    weight = 0
    parameters = None
    for feature in document.features:
        if feature.suppressed:
            continue
        if feature.kind == 'pattern':
            try:
                parameters = parameters or Parameters(document.parameters)
                count = int(parameters.number(dict(feature.values).get('count'), ''))
            except (ModelError, TypeError, ValueError, OverflowError):
                count = 128
            weight += 8 + max(0, count)
        elif feature.kind == 'hole':
            weight += 1
        elif feature.kind in ('fillet', 'chamfer'):
            weight += 16
        elif feature.kind in ('extrude', 'revolve'):
            weight += 4
        else:
            weight += 64
    allowance_mib = 16 + (entities + 31) // 32 + (weight + 3) // 4
    return allowance_mib * MIB


class CommitAdmission:
    def __init__(self, process_list, limit_bytes, sample=None):
        self._processes = process_list
        self._sample = sample if sample is not None else _process_memory_reader()
        self.limit_bytes = limit_bytes
        self.headroom_bytes = 8 * MIB
        self._condition = Condition()
        self._reserved = {}
        self._startups = {}

    def _current(self):
        current = {}
        for process in self._processes():
            if process.is_alive():
                try:
                    current[process.pid] = self._sample(process.pid)
                except OSError:
                    if process.is_alive():
                        raise
        return current

    def _projected_total(self, current):
        estimates = self._reserved.copy()
        unregistered = 0
        for pid, bytes_required in self._startups.values():
            if pid in current:
                estimates[pid] = max(bytes_required, estimates.get(pid, 0))
            else:
                unregistered += bytes_required
        # Count each live PID once, at its observed or reserved peak. A start
        # without an observed live PID still occupies its forecast allowance.
        return unregistered + sum(max(value, estimates.get(pid, 0)) for pid, value in current.items())

    def _project(self, pid, estimate):
        current = self._current()
        if pid not in current:
            raise ProcessLookupError('Rekenproces gestopt vóór commitreservering')
        return current[pid], self._projected_total(current) + estimate + self.headroom_bytes

    @contextmanager
    def reserve_startup(self, estimated_bytes, cancelled, deadline):
        token = object()
        with self._condition:
            while True:
                if cancelled():
                    raise CommitAdmissionCancelled
                total = self._projected_total(self._current()) + estimated_bytes + self.headroom_bytes
                if total <= self.limit_bytes:
                    self._startups[token] = (None, estimated_bytes)
                    break
                remaining = deadline - monotonic()
                if remaining <= 0:
                    raise CommitAdmissionDenied('Te weinig commitruimte om de reserve te starten')
                self._condition.wait(min(.025, remaining))

        def register(pid, attach):
            with self._condition:
                attach()
                self._startups[token] = (pid, estimated_bytes)

        try:
            yield register
        finally:
            with self._condition:
                del self._startups[token]
                self._condition.notify_all()

    @contextmanager
    def reserve(self, pid, estimated_bytes, cancelled, deadline):
        offered = perf_counter_ns()
        waits = 0
        with self._condition:
            if pid in self._reserved:
                raise RuntimeError('Een rekenproces heeft al een commitreservering')
            while True:
                if cancelled():
                    raise CommitAdmissionCancelled
                baseline, total = self._project(pid, estimated_bytes)
                if total <= self.limit_bytes:
                    self._reserved[pid] = baseline + estimated_bytes
                    break
                if (not self._reserved and not self._startups
                        or deadline is not None and monotonic() >= deadline):
                    raise CommitAdmissionDenied('De commitgrens is te laag voor de verwachte bewerking')
                waits += 1
                remaining = None if deadline is None else max(0, deadline - monotonic())
                self._condition.wait(.025 if remaining is None else min(.025, remaining))
        try:
            yield {'estimated_bytes': estimated_bytes, 'baseline_bytes': baseline, 'projected_bytes': total,
                   'limit_bytes': self.limit_bytes, 'wait_count': waits,
                   'wait_ms': (perf_counter_ns() - offered) / 1e6}
        finally:
            with self._condition:
                del self._reserved[pid]
                self._condition.notify_all()
