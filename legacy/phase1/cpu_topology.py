"""Discover physical Windows cores and affinitize native workers across groups."""

import ctypes
from ctypes import wintypes
from functools import cache
import os
from struct import Struct
from typing import NamedTuple


_HEADER = Struct('<II')
_CPU_SET = Struct('<IH6B')
_CPU_SET_INFORMATION = 0
_CACHE_RELATIONSHIP = 2
_CACHE_HEADER = Struct('<BBHIi18xH')
_CACHE_AFFINITY = Struct('<QH6x')
_INSUFFICIENT_BUFFER = 122
_PARKED, _ALLOCATED, _ALLOCATED_TO_PROCESS = 1, 2, 4


class CpuTarget(NamedTuple):
    """A group-relative logical CPU with its Windows scheduling ID."""

    group: int
    logical_index: int
    cpu_set_id: int


class _CpuRecord(NamedTuple):
    target: CpuTarget
    core_index: int
    efficiency: int
    flags: int


class CacheTopology(NamedTuple):
    """Last-level cache groups, each containing physical cores and their SMT siblings."""

    groups: tuple[tuple[tuple[CpuTarget, ...], ...], ...]


class _GroupAffinity(ctypes.Structure):
    _fields_ = [('mask', ctypes.c_size_t), ('group', ctypes.c_ushort), ('reserved', ctypes.c_ushort * 3)]


def cpu_location(cpu):
    """Identify both current CPU targets and legacy group-zero integer IDs."""
    if type(cpu) is int and cpu >= 0:
        return 0, cpu
    if (isinstance(cpu, CpuTarget) and all(type(value) is int for value in cpu)
            and 0 <= cpu.group <= 0xFFFF and 0 <= cpu.logical_index < 64 and 0 <= cpu.cpu_set_id <= 0xFFFFFFFF):
        return cpu.group, cpu.logical_index
    raise ValueError(f'Invalid processor target {cpu!r}')


def _records(raw):
    """Parse Windows' variable-size SYSTEM_CPU_SET_INFORMATION records."""
    offset = 0
    while offset < len(raw):
        if len(raw) - offset < _HEADER.size:
            raise RuntimeError('Incomplete Windows CPU Set header')
        size, kind = _HEADER.unpack_from(raw, offset)
        if size < _HEADER.size or size > len(raw) - offset:
            raise RuntimeError('Invalid Windows CPU Set record length')
        if kind == _CPU_SET_INFORMATION:
            if size < _HEADER.size + _CPU_SET.size:
                raise RuntimeError('Incomplete Windows CPU Set record')
            identifier, group, logical, core, _, _, efficiency, flags = _CPU_SET.unpack_from(raw, offset + _HEADER.size)
            if logical >= 64:
                raise RuntimeError('Invalid logical processor index in Windows CPU Set record')
            yield _CpuRecord(CpuTarget(group, logical, identifier), core, efficiency, flags)
        offset += size


def _selectable(records, groups, affinity_masks, default_ids):
    for record in records:
        target = record.target
        if target.group not in groups or default_ids and target.cpu_set_id not in default_ids:
            continue
        if target.group in affinity_masks and not affinity_masks[target.group] & (1 << target.logical_index):
            continue
        if record.flags & _ALLOCATED and not record.flags & _ALLOCATED_TO_PROCESS:
            continue
        yield record


def _physical_targets(records):
    # Core indices are relative to a processor group. Parked cores remain
    # eligible, but prefer an awake sibling when there is one.
    selected = {}
    for record in records:
        key = record.target.group, record.core_index
        priority = bool(record.flags & _PARKED), record.target.logical_index, record.target.cpu_set_id
        if key not in selected or priority < selected[key][0]:
            selected[key] = priority, record
    ordered = sorted((record for _, record in selected.values()),
                     key=lambda record: (-record.efficiency, *record.target))
    return tuple(record.target for record in ordered)


@cache
def _windows():
    if os.name != 'nt' or ctypes.sizeof(ctypes.c_void_p) != 8:
        raise RuntimeError('Windows CPU Set discovery requires 64-bit Windows')
    api = ctypes.WinDLL('kernel32', use_last_error=True)
    size_pointer = ctypes.POINTER(ctypes.c_size_t)
    uint_pointer = ctypes.POINTER(ctypes.c_uint32)
    signatures = {
        'GetCurrentProcess': (wintypes.HANDLE, ()),
        'GetCurrentThread': (wintypes.HANDLE, ()),
        'GetMaximumProcessorGroupCount': (ctypes.c_ushort, ()),
        'GetActiveProcessorGroupCount': (ctypes.c_ushort, ()),
        'GetProcessGroupAffinity': (wintypes.BOOL, (wintypes.HANDLE, ctypes.POINTER(ctypes.c_ushort),
                                                   ctypes.POINTER(ctypes.c_ushort))),
        'GetThreadGroupAffinity': (wintypes.BOOL, (wintypes.HANDLE, ctypes.POINTER(_GroupAffinity))),
        'GetProcessAffinityMask': (wintypes.BOOL, (wintypes.HANDLE, size_pointer, size_pointer)),
        'SetProcessAffinityMask': (wintypes.BOOL, (wintypes.HANDLE, ctypes.c_size_t)),
        'GetSystemCpuSetInformation': (wintypes.BOOL, (ctypes.c_void_p, ctypes.c_uint32, uint_pointer,
                                                     wintypes.HANDLE, ctypes.c_uint32)),
        'GetLogicalProcessorInformationEx': (wintypes.BOOL, (ctypes.c_int, ctypes.c_void_p, uint_pointer)),
        'GetProcessDefaultCpuSets': (wintypes.BOOL, (wintypes.HANDLE, uint_pointer, ctypes.c_uint32, uint_pointer)),
        'SetProcessDefaultCpuSets': (wintypes.BOOL, (wintypes.HANDLE, uint_pointer, ctypes.c_uint32)),
    }
    for name, (restype, argtypes) in signatures.items():
        try:
            function = getattr(api, name)
        except AttributeError as error:
            raise RuntimeError(f'The Windows processor API lacks {name}') from error
        function.restype = restype
        function.argtypes = argtypes
    return api


def _read_array(call, item_type):
    count = 0
    while True:
        actual = ctypes.c_uint32()
        buffer = (item_type * count)() if count else None
        if call(buffer, count, ctypes.byref(actual)):
            if actual.value > count:
                raise RuntimeError('The Windows processor API reported an invalid size')
            return buffer[:actual.value] if actual.value else ()
        error = ctypes.get_last_error()
        if error != _INSUFFICIENT_BUFFER or actual.value <= count:
            raise ctypes.WinError(error)
        count = actual.value


def _process_groups(api, process):
    count = ctypes.c_ushort(api.GetMaximumProcessorGroupCount())
    groups = (ctypes.c_ushort * count.value)()
    if not api.GetProcessGroupAffinity(process, ctypes.byref(count), groups):
        raise ctypes.WinError(ctypes.get_last_error())
    return frozenset(groups[:count.value])


def _process_mask(api, process):
    allowed, system = ctypes.c_size_t(), ctypes.c_size_t()
    if not api.GetProcessAffinityMask(process, ctypes.byref(allowed), ctypes.byref(system)):
        raise ctypes.WinError(ctypes.get_last_error())
    return allowed.value


def _default_ids(api, process):
    return frozenset(_read_array(lambda buffer, count, actual:
                                 api.GetProcessDefaultCpuSets(process, buffer, count, actual), ctypes.c_uint32))


def _cpu_records(api, process):
    data = _read_array(lambda buffer, count, actual:
                       api.GetSystemCpuSetInformation(buffer, count, actual, process, 0), ctypes.c_ubyte)
    return _records(bytes(data))


@cache
def _windows_core_locations():
    api = _windows()
    return {(record.target.group, record.target.logical_index): (record.target.group, record.core_index)
            for record in _cpu_records(api, api.GetCurrentProcess())}


def core_identity(cpu):
    """Identify the physical core even if Windows selects a different SMT sibling."""
    location = cpu_location(cpu)
    if os.name == 'nt':
        try:
            return _windows_core_locations()[location]
        except (KeyError, OSError, RuntimeError):
            pass
    return location


def host_core_capacity():
    """Return the ledger capacity before process-specific affinity filtering."""
    if os.name == 'nt':
        try:
            cores = set(_windows_core_locations().values())
            if cores:
                return len(cores)
        except (OSError, RuntimeError):
            pass
    return os.cpu_count() or 1


def _available_records(api, process):
    groups = _process_groups(api, process)
    affinity = _GroupAffinity()
    if not api.GetThreadGroupAffinity(api.GetCurrentThread(), ctypes.byref(affinity)):
        raise ctypes.WinError(ctypes.get_last_error())
    mask = _process_mask(api, process)
    masks = {affinity.group: mask} if mask else {}
    return _selectable(_cpu_records(api, process), groups, masks, _default_ids(api, process))


def physical_cpus(maximum=None):
    """Select one available logical CPU per physical Windows core, across groups."""
    if maximum is not None and (type(maximum) is not int or maximum < 1):
        raise ValueError('A processor limit must be a positive integer')
    api = _windows()
    return _physical_targets(_available_records(api, api.GetCurrentProcess()))[:maximum]


def logical_cpus():
    """Return all allowed logical CPUs, preferred physical representatives first."""
    api = _windows()
    records = list(_available_records(api, api.GetCurrentProcess()))
    representatives = _physical_targets(records)
    primary = frozenset(representatives)
    siblings = sorted((record for record in records if record.target not in primary),
                      key=lambda record: (-record.efficiency, *record.target))
    return (*representatives, *(record.target for record in siblings))


def _cache_records(raw):
    """Parse Win64 CACHE_RELATIONSHIP records, including processor-group masks."""
    offset = 0
    while offset < len(raw):
        if len(raw) - offset < _HEADER.size:
            raise RuntimeError('Incomplete Windows cache record header')
        relationship, size = _HEADER.unpack_from(raw, offset)
        if size < _HEADER.size or size > len(raw) - offset:
            raise RuntimeError('Invalid Windows cache record length')
        if relationship == _CACHE_RELATIONSHIP:
            start = offset + _HEADER.size
            if size < _HEADER.size + _CACHE_HEADER.size:
                raise RuntimeError('Incomplete Windows cache relationship')
            level, _, _, _, kind, count = _CACHE_HEADER.unpack_from(raw, start)
            start += _CACHE_HEADER.size
            count = count or 1
            if start + count * _CACHE_AFFINITY.size > offset + size:
                raise RuntimeError('Incomplete Windows cache affinity masks')
            masks = tuple(_CACHE_AFFINITY.unpack_from(raw, start + i * _CACHE_AFFINITY.size) for i in range(count))
            if kind in (0, 2) and level:
                yield level, masks
        offset += size


@cache
def _windows_cache_locations():
    api = _windows()

    def query(buffer, capacity, actual):
        # This Windows API treats the buffer length as an input/output argument.
        ctypes.cast(actual, ctypes.POINTER(ctypes.c_uint32)).contents.value = capacity
        return api.GetLogicalProcessorInformationEx(_CACHE_RELATIONSHIP, buffer, actual)

    records = _cache_records(bytes(_read_array(query, ctypes.c_ubyte)))
    locations = {}
    for index, (level, masks) in enumerate(records):
        for mask, group in masks:
            for logical in range(mask.bit_length()):
                if mask & (1 << logical):
                    location = group, logical
                    if location not in locations or level > locations[location][0]:
                        locations[location] = level, index
    return locations


def cache_topology():
    """Use the highest data/unified cache reported for each available Windows core."""
    api = _windows()
    records = list(_available_records(api, api.GetCurrentProcess()))
    primary = _physical_targets(records)
    locations = _windows_cache_locations()
    physical = {}
    keys = {}
    for record in records:
        key = record.target.group, record.core_index
        keys[record.target] = key
        physical.setdefault(key, []).append(record.target)
    groups = {}
    for cpu in primary:
        key = keys[cpu]
        # Keep siblings together even when the OS exposes a mask for just one of them.
        siblings = (cpu, *(target for target in sorted(physical[key]) if target != cpu))
        last_level = max((locations.get(cpu_location(target), ()) for target in siblings), default=())
        group = ('cache', last_level[1]) if last_level else ('core', *key)
        groups.setdefault(group, []).append(siblings)
    return CacheTopology(tuple(tuple(group) for group in groups.values()))


def cpu_pool_sets(slots, threads_per_job, *, cpus=None, allow_smt=False, topology=None, prefer_last=False):
    """Assign disjoint CPU pools within a cache group whenever a pool fits there."""
    if any(type(value) is not int or value < 1 for value in (slots, threads_per_job)):
        raise ValueError('Gebruik positieve aantallen rekenslots en threads')
    topology = cache_topology() if topology is None else topology
    source = None if cpus is None else tuple(cpus)
    offered = None if source is None else {cpu_location(cpu): cpu for cpu in source}
    if source is not None and len(offered) != len(source):
        raise ValueError('Geef iedere beschikbare logische processor één keer op')
    groups = []
    recognized = set()
    for cluster in topology.groups:
        cores = []
        for siblings in cluster:
            targets = []
            for cpu in siblings:
                location = cpu_location(cpu)
                if offered is None or location in offered:
                    targets.append(cpu if offered is None else offered[location])
                    recognized.add(location)
            if targets:
                if offered is not None and len(targets) > 1 and not allow_smt:
                    raise ValueError('SMT-broers vereisen expliciete toestemming')
                cores.append(targets)
        if cores:
            groups.append(cores)
    if offered is not None and recognized != offered.keys():
        raise ValueError('Een gevraagde processor is niet beschikbaar in de topologie')
    demand = slots * threads_per_job
    allow_smt = allow_smt and demand > sum(map(len, groups))
    if prefer_last:
        groups.reverse()
        for group in groups:
            group.reverse()
    available = [[core[0] for core in group] for group in groups]
    if allow_smt:
        for bucket, group in zip(available, groups, strict=True):
            bucket.extend(cpu for core in group for cpu in core[1:])
    if sum(map(len, available)) < demand:
        raise ValueError('Onvoldoende afzonderlijke processors voor de gevraagde rekenpools')
    result = []
    for _ in range(slots):
        fitting = [bucket for bucket in available if len(bucket) >= threads_per_job]
        if fitting:
            bucket = min(fitting, key=len)
            assigned, bucket[:threads_per_job] = bucket[:threads_per_job], []
        else:
            assigned = []
            for bucket in sorted(available, key=len, reverse=True):
                count = threads_per_job - len(assigned)
                assigned.extend(bucket[:count])
                del bucket[:count]
                if len(assigned) == threads_per_job:
                    break
        result.append(tuple(assigned))
    return tuple(result)


def set_affinity(cpus):
    """Apply and confirm the CPU assignment of the calling worker process."""
    cpus = tuple(cpus)
    locations = [cpu_location(item) for item in cpus]
    if not locations or len(set(locations)) != len(locations):
        raise ValueError('A worker needs distinct logical CPU locations')
    if os.name != 'nt':
        if any(group for group, _ in locations):
            raise ValueError('Processor groups are available only on Windows')
        indexes = {logical for _, logical in locations}
        os.sched_setaffinity(0, indexes)
        if os.sched_getaffinity(0) != indexes:
            raise RuntimeError('The OS did not apply the requested worker affinity')
        return 'linux-mask'

    api = _windows()
    process = api.GetCurrentProcess()
    available = sorted(record.target for record in _available_records(api, process))
    by_location = {}
    for target in available:
        by_location.setdefault(cpu_location(target), target)
    available_targets = set(available)
    targets = []
    for cpu, location in zip(cpus, locations):
        target = by_location.get(location) if type(cpu) is int else cpu
        if target not in available_targets:
            raise ValueError(f'Processor {cpu!r} is unavailable to this worker')
        targets.append(target)

    if api.GetActiveProcessorGroupCount() == 1:
        mask = sum(1 << target.logical_index for target in targets)
        if not api.SetProcessAffinityMask(process, mask):
            raise ctypes.WinError(ctypes.get_last_error())
        if _process_mask(api, process) != mask:
            raise RuntimeError('Windows did not apply the requested worker affinity')
        return 'process-mask'

    ids = [target.cpu_set_id for target in targets]
    values = (ctypes.c_uint32 * len(ids))(*ids)
    if not api.SetProcessDefaultCpuSets(process, values, len(ids)):
        raise ctypes.WinError(ctypes.get_last_error())
    if _default_ids(api, process) != set(ids):
        raise RuntimeError('Windows did not apply the requested worker CPU Sets')
    return 'group-cpu-sets'
