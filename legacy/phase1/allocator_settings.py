"""Choose an allocator before spawning exact workers and cap their extra commit."""

from argparse import Action
from contextlib import contextmanager
import ctypes as C
from ctypes import wintypes as W
from dataclasses import dataclass
from functools import cache
import json
from math import ceil
from multiprocessing import set_executable, spawn
import os
from pathlib import Path
import sys
from threading import RLock
from uuid import uuid4


MIB = 1024**2
PROFILES = ('zuinig', 'snel')
_START_LOCK = RLock()
_PROFILE = 'OPUS_ALLOCATOR_PROFILE'
_EXTRA = 'OPUS_ALLOCATOR_EXTRA_MIB'
_BASE = 'OPUS_ALLOCATOR_BASE_MIB'
_LAUNCHER = 'OPUS_ALLOCATOR_PROFILE_LAUNCHER'
_CATALOG = 'OPUS_ALLOCATOR_CATALOG'
_ROOT = Path(__file__).resolve().parents[1]
_STRATEGIES = {'snel': ('default', 'purge0', 'purge0_arena64')}


@cache
def _catalog(path):
    if not path.is_file():
        return {}
    return json.loads(path.read_text(encoding='utf-8'))['cells']


def _configured_catalog():
    default = _ROOT / 'audit/results/d7-catalog.json'
    if not default.is_file():
        default = _ROOT / 'audit/results/d5-catalog.json'
    return _catalog(Path(os.environ.get(_CATALOG, default)))


class _ShowAllocatorTable(Action):
    def __call__(self, parser, namespace, values, option_string=None):
        catalog = _configured_catalog()
        if not catalog:
            print('Er is nog geen gekwalificeerde allocatortabel beschikbaar.')
        for cell, options in sorted(catalog.items()):
            for name, result in options.items():
                outcome = 'beschikbaar' if result['eligible'] else 'uitgesloten'
                if cell.startswith('worker/') and result['eligible'] and name != 'ucrt':
                    outcome = 'gekwalificeerd voor native proef'
                print(f"{cell} | {name} | {result['gain_percent']:+.1f}% | "
                      f"{result['extra_commit_mib']:+.1f} MiB | {outcome}")
        parser.exit()


def add_allocator_options(parser):
    parser.add_argument('--allocator', choices=PROFILES,
                        type=lambda name: 'zuinig' if name == 'gebalanceerd' else name, help='Geheugenprofiel voor nieuwe exacte rekenprocessen')
    parser.add_argument('--allocator-extra-mib', type=int, help='Maximale extra commit in MiB per exacte rekenpool')
    parser.add_argument('--allocator-base-mib', type=int, help='Basiscommit in MiB per proces, standaard 192')
    parser.add_argument('--allocator-tabel', action=_ShowAllocatorTable, nargs=0,
                        help='Toon gemeten tijdwinst en extra commit per allocatorprofiel')


def configure_allocator(args):
    for key, value in ((_PROFILE, args.allocator), (_EXTRA, args.allocator_extra_mib), (_BASE, args.allocator_base_mib)):
        if value is not None:
            os.environ[key] = str(value)
    _settings()


def _settings():
    profile = os.environ.get(_PROFILE, 'zuinig')
    if profile == 'gebalanceerd':
        profile = 'zuinig'
    try:
        capacity = int(os.environ.get(_EXTRA, '64'))
        base = int(os.environ.get(_BASE, '192'))
    except ValueError as error:
        raise ValueError('Gebruik gehele MiB voor het allocatorbudget') from error
    if profile not in PROFILES or not 0 <= capacity <= 1024**2 or not 1 <= base <= 1024**2:
        raise ValueError('Ongeldig allocatorprofiel of commitbudget')
    launcher = Path(os.environ.get(_LAUNCHER, _ROOT / '.cache/opus-allocator-runtime/opus_compute_python.exe'))
    return profile, capacity, base, launcher


@dataclass(frozen=True)
class AllocatorSelection:
    requested: str
    profile: str
    slots: int
    extra_mib: int
    base_mib: int
    launcher: Path | None
    strategy: str = 'ucrt'

    @property
    def pool_limit_bytes(self):
        return (self.slots * self.base_mib + self.extra_mib) * MIB if self.launcher else None


def _qualified_candidates(catalog, slots, capacity, threads, role, requested):
    if role != 'part':
        # Native C++ thread-group measurements do not identify the cost of the
        # current heterogeneous Python worker processes.
        return []
    cells = [catalog.get(f'{role}/{family}/{threads}', {}) for family in ('small', 'plate150')]
    if threads == 4 and not all(cell.get('default', {}).get('measurement', '').startswith('achteraf')
                                for cell in cells) and not cells[0].get('default', {}).get('d6_aa_qualified'):
        # D5's A/A effect exceeded the measured gain on the small part.
        return []
    options = []
    for strategy in _STRATEGIES[requested]:
        offers = [cell.get(strategy) for cell in cells]
        if not all(offer and offer['eligible'] for offer in offers):
            continue
        estimate = max(0, ceil(max(offer['extra_commit_mib'] for offer in offers)))
        count = min(slots, capacity // estimate) if estimate else slots
        minimum_gain = min(offer['gain_percent'] for offer in offers)
        if count:
            options.append((count, minimum_gain, -estimate, strategy))
    return options


def select_allocator(slots, threads, role, *, selection=None):
    requested, capacity, base, launcher = _settings()
    if selection is not None:
        requested, capacity = selection
    if requested == 'zuinig' or capacity == 0:
        return AllocatorSelection(requested, 'zuinig', slots, 0, base, None)
    candidates = _qualified_candidates(_configured_catalog(), slots, capacity, threads, role, requested)
    if not candidates or os.name != 'nt' or not launcher.is_file():
        return AllocatorSelection(requested, 'zuinig', slots, 0, base, None)
    count, _gain, negative_commit, strategy = max(candidates)
    return AllocatorSelection(requested, 'snel', count, -count * negative_commit, base, launcher.resolve(), strategy)


def profile_budget():
    requested, capacity, _base, _launcher = _settings()
    return requested, capacity


def set_profile_budget(profile, capacity):
    if profile not in PROFILES or type(capacity) is not int or not 0 <= capacity <= 1024**2:
        raise ValueError('Gebruik een geldig profiel en een geheel budget in MiB')
    os.environ.update({_PROFILE: profile, _EXTRA: str(capacity)})


def profile_budget_preview(profile, capacity):
    from .cpu_topology import cache_topology

    sizes = tuple(map(len, cache_topology().groups))
    threads = min(sizes, default=1)
    slots = sum(size // threads for size in sizes) or 1
    chosen = select_allocator(slots, threads, 'part', selection=(profile, capacity))
    if chosen.strategy == 'ucrt':
        gains = [0.0, 0.0]
    else:
        catalog = _configured_catalog()
        gains = [catalog[f'part/{family}/{threads}'][chosen.strategy]['gain_percent']
                 for family in ('small', 'plate150')]
    return {'requested': profile, 'budget_mib': capacity, 'active_profile': chosen.profile,
            'slots': chosen.slots, 'extra_commit_mib': chosen.extra_mib,
            'gain_percent_range': [min(gains), max(gains)]}


@contextmanager
def _launch_environment(selection, guard):
    if selection is None or selection.launcher is None:
        yield
        return
    if guard is None:
        raise RuntimeError('Een mimalloc-rekenpool vereist een actief commitbudget')
    previous_launcher = spawn.get_executable()
    dlls = Path(sys.prefix) / 'Lib/site-packages/cadquery_ocp_novtk.libs'
    purges_immediately = selection.strategy.startswith('purge0')
    updates = {
        'MIMALLOC_DISABLE_REDIRECT': '0',
        'MIMALLOC_PURGE_DELAY': '0' if purges_immediately else '1000',
        'OPUS_ALLOCATOR_BASE_PYTHON': sys.executable,
        # The shipped native launcher uses these two values as purge-policy tokens.
        'OPUS_ALLOCATOR_ACTIVE_PROFILE': 'gebalanceerd' if purges_immediately else 'snel',
        'OPUS_ALLOCATOR_PROFILE_LABEL': selection.profile,
        'OPUS_ALLOCATOR_ACTIVE_STRATEGY': selection.strategy,
        'OPUS_ALLOCATOR_JOB': guard.name,
        'PATH': os.pathsep.join(map(str, (Path(sys.base_prefix), dlls, os.environ.get('PATH', '')))),
    }
    if selection.strategy == 'purge0_arena64':
        updates['MIMALLOC_ARENA_RESERVE'] = '64M'
    previous = {key: value for key, value in os.environ.items()
                if key in updates or key.upper().startswith('MIMALLOC_')}
    try:
        for key in previous:
            del os.environ[key]
        os.environ.update(updates)
        set_executable(str(selection.launcher))
        yield
    finally:
        set_executable(os.fsdecode(previous_launcher))
        for key in updates:
            os.environ.pop(key, None)
        os.environ.update(previous)


def start_process(process, selection=None, guard=None):
    # Multiprocessing's executable and environment are process-global. Opus
    # serializes starts and restores both before giving another worker its turn.
    with _START_LOCK, _launch_environment(selection, guard):
        process.start()
        if guard is not None and (selection is None or selection.launcher is None):
            try:
                guard.assign(process.pid)
            except BaseException:
                if process.is_alive():
                    process.kill()
                process.join()
                raise


class _BasicLimit(C.Structure):
    _fields_ = [('process_time', C.c_int64), ('job_time', C.c_int64), ('flags', W.DWORD),
                ('minimum_working', C.c_size_t), ('maximum_working', C.c_size_t), ('active_processes', W.DWORD),
                ('affinity', C.c_size_t), ('priority', W.DWORD), ('scheduling', W.DWORD)]


class _ExtendedLimit(C.Structure):
    _fields_ = [('basic', _BasicLimit), ('io', C.c_uint64 * 6), ('process_memory', C.c_size_t),
                ('job_memory', C.c_size_t), ('peak_process', C.c_size_t), ('peak_job', C.c_size_t)]


class _CompletionPort(C.Structure):
    _fields_ = [('key', C.c_void_p), ('handle', W.HANDLE)]


@cache
def _job_api():
    kernel = C.WinDLL('kernel32', use_last_error=True)
    signatures = (
        ('CreateJobObjectW', W.HANDLE, (C.c_void_p, W.LPCWSTR)),
        ('SetInformationJobObject', W.BOOL, (W.HANDLE, C.c_int, C.c_void_p, W.DWORD)),
        ('QueryInformationJobObject', W.BOOL, (W.HANDLE, C.c_int, C.c_void_p, W.DWORD, C.c_void_p)),
        ('CloseHandle', W.BOOL, (W.HANDLE,)),
        ('CreateIoCompletionPort', W.HANDLE, (W.HANDLE, W.HANDLE, C.c_size_t, W.DWORD)),
        ('GetQueuedCompletionStatus', W.BOOL, (W.HANDLE, C.POINTER(W.DWORD), C.POINTER(C.c_size_t),
                                               C.POINTER(C.c_void_p), W.DWORD)),
        ('OpenProcess', W.HANDLE, (W.DWORD, W.BOOL, W.DWORD)),
        ('AssignProcessToJobObject', W.BOOL, (W.HANDLE, W.HANDLE)),
    )
    for name, result, arguments in signatures:
        function = getattr(kernel, name)
        function.argtypes, function.restype = arguments, result
    return kernel


class AllocatorCommitLimit:
    """Use a Windows Job Object to enforce the pool's absolute commit limit."""

    def __init__(self, selection, *, limit_bytes=None):
        self.name = f'Local\\OpusAllocator-{uuid4().hex}'
        self.limit_bytes = selection.pool_limit_bytes if limit_bytes is None else limit_bytes
        if type(self.limit_bytes) is not int or self.limit_bytes <= 0:
            raise ValueError('Gebruik een positieve commitgrens in bytes')
        self.api = _job_api()
        self.port = None
        self.event_lock = RLock()
        self.limit_events = {}
        self.handle = self.api.CreateJobObjectW(None, self.name)
        if not self.handle:
            raise C.WinError(C.get_last_error())
        limits = _ExtendedLimit()
        limits.basic.flags = 0x0200 | 0x2000  # JOB_MEMORY | KILL_ON_JOB_CLOSE
        limits.job_memory = self.limit_bytes
        if not self.api.SetInformationJobObject(self.handle, 9, C.byref(limits), C.sizeof(limits)):
            error = C.WinError(C.get_last_error())
            self.close()
            raise error
        self.port = self.api.CreateIoCompletionPort(W.HANDLE(-1), None, 0, 1)
        association = _CompletionPort(1, self.port)
        if not self.port or not self.api.SetInformationJobObject(
            self.handle, 7, C.byref(association), C.sizeof(association)
        ):
            error = C.WinError(C.get_last_error())
            self.close()
            raise error

    def assign(self, pid):
        process = self.api.OpenProcess(0x101, False, pid)  # SET_QUOTA | TERMINATE
        if not process:
            raise C.WinError(C.get_last_error())
        try:
            if not self.api.AssignProcessToJobObject(self.handle, process):
                raise C.WinError(C.get_last_error())
        finally:
            self.api.CloseHandle(process)

    def peak_bytes(self):
        limits = _ExtendedLimit()
        if not self.api.QueryInformationJobObject(self.handle, 9, C.byref(limits), C.sizeof(limits), None):
            raise C.WinError(C.get_last_error())
        return limits.peak_job

    def limit_event_count(self, pid=None, *, wait_ms=0):
        """Return job-memory notifications for one process or the whole pool."""
        with self.event_lock:
            while True:
                message, key, process = W.DWORD(), C.c_size_t(), C.c_void_p()
                if not self.api.GetQueuedCompletionStatus(self.port, C.byref(message), C.byref(key),
                                                           C.byref(process), wait_ms):
                    error = C.get_last_error()
                    if error != 258:
                        raise C.WinError(error)
                    return sum(self.limit_events.values()) if pid is None else self.limit_events.get(pid, 0)
                if message.value == 10:
                    notified = process.value
                    self.limit_events[notified] = self.limit_events.get(notified, 0) + 1
                wait_ms = 0

    def close(self):
        if self.handle:
            self.api.CloseHandle(self.handle)
            self.handle = None
        if self.port:
            self.api.CloseHandle(self.port)
            self.port = None
