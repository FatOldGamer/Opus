"""Compare direct and warmed spawn execution of eight independent OCCT bodies."""

import argparse
from concurrent.futures import ProcessPoolExecutor
from contextlib import ExitStack, contextmanager
import ctypes
from ctypes import wintypes
from functools import cache
from importlib.metadata import version
import json
from math import isclose, pi
import multiprocessing
import os
import platform
from statistics import median
from struct import Struct
import sys
from time import perf_counter_ns

from .geometry import cut, extrude, fillet, measure, split


BODY_COUNT = 8
RELATION_PROCESSOR_CORE = 0
ERROR_INSUFFICIENT_BUFFER = 122
# Windows x64 SYSTEM_LOGICAL_PROCESSOR_INFORMATION_EX for RelationProcessorCore.
CORE_RECORD = Struct("<IIBB20xHQH6x")
_local_cpu = None


def _evaluate(job):
    body_index, repetitions = job
    width = 40.0 + body_index * 4
    has_hole = body_index % 2 == 1
    expected_volume = width * (240 - (4 - pi)) - (40 * pi if has_hole else 0)
    first = None
    for _ in range(repetitions):
        stage = extrude(width)
        stage = cut(stage, 10 if has_hole else -8)
        stage = fillet(stage, 2)
        result = measure(split(stage, width))
        if (
            not result["valid"]
            or result["solids"] != 2
            or not isclose(result["volume"], expected_volume, rel_tol=0, abs_tol=1e-6)
            or any(len(result["references"][name]) != 2 for name in ("face", "edge"))
        ):
            raise RuntimeError(f"Geometry oracle failed for body {body_index}")
        if first is not None and first != result:
            raise RuntimeError(f"Repeated geometry differs for body {body_index}")
        first = result
    return os.getpid(), _local_cpu, first


@cache
def _windows_api():
    if sys.platform != "win32" or ctypes.sizeof(ctypes.c_void_p) != 8:
        raise RuntimeError("Physical core pinning requires 64-bit Windows")
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.GetLogicalProcessorInformationEx.argtypes = (
        wintypes.DWORD, ctypes.c_void_p, ctypes.POINTER(wintypes.DWORD)
    )
    kernel.GetLogicalProcessorInformationEx.restype = wintypes.BOOL
    kernel.GetCurrentProcess.argtypes = ()
    kernel.GetCurrentProcess.restype = wintypes.HANDLE
    kernel.GetProcessAffinityMask.argtypes = (
        wintypes.HANDLE, ctypes.POINTER(ctypes.c_size_t), ctypes.POINTER(ctypes.c_size_t)
    )
    kernel.GetProcessAffinityMask.restype = wintypes.BOOL
    kernel.SetProcessAffinityMask.argtypes = (wintypes.HANDLE, ctypes.c_size_t)
    kernel.SetProcessAffinityMask.restype = wintypes.BOOL
    return kernel


def _process_mask():
    kernel = _windows_api()
    mask = ctypes.c_size_t()
    system_mask = ctypes.c_size_t()
    if not kernel.GetProcessAffinityMask(kernel.GetCurrentProcess(), ctypes.byref(mask), ctypes.byref(system_mask)):
        raise ctypes.WinError(ctypes.get_last_error())
    return mask.value


def _set_process_mask(mask):
    kernel = _windows_api()
    if not kernel.SetProcessAffinityMask(kernel.GetCurrentProcess(), mask):
        raise ctypes.WinError(ctypes.get_last_error())
    if _process_mask() != mask:
        raise RuntimeError("Windows did not apply the requested process affinity")


def _topology():
    kernel = _windows_api()
    length = wintypes.DWORD()
    query = kernel.GetLogicalProcessorInformationEx
    if not query(RELATION_PROCESSOR_CORE, None, ctypes.byref(length)):
        error = ctypes.get_last_error()
        if error != ERROR_INSUFFICIENT_BUFFER:
            raise ctypes.WinError(error)
    buffer = ctypes.create_string_buffer(length.value)
    if not query(RELATION_PROCESSOR_CORE, buffer, ctypes.byref(length)):
        raise ctypes.WinError(ctypes.get_last_error())

    cores = []
    process_mask = _process_mask()
    offset = 0
    while offset < length.value:
        relation, size, _, efficiency, group_count, mask, group = CORE_RECORD.unpack_from(buffer, offset)
        if relation != RELATION_PROCESSOR_CORE or size != CORE_RECORD.size or group_count != 1:
            raise RuntimeError("Unexpected Windows processor core record")
        if group != 0:
            raise RuntimeError("Physical core pinning supports a single Windows processor group")
        logical = [cpu for cpu in range(mask.bit_length()) if mask & (1 << cpu)]
        allowed = [cpu for cpu in logical if process_mask & (1 << cpu)]
        cores.append({"logical_cpus": logical, "allowed_logical_cpus": allowed, "efficiency_class": efficiency})
        offset += size

    eligible = sorted(
        (core for core in cores if core["allowed_logical_cpus"]),
        key=lambda core: (-core["efficiency_class"], core["allowed_logical_cpus"][0]),
    )
    selected = [core["allowed_logical_cpus"][0] for core in eligible[:BODY_COUNT]]
    return {
        "mode": "windows_physical_cores",
        "group": 0,
        "cores": cores,
        "selected_logical_cpus": selected,
        "direct_and_one_worker_logical_cpu": selected[0] if selected else None,
        "selection": "Higher efficiency class first, then lowest allowed logical CPU per core",
    }


@contextmanager
def _direct_affinity(cpu):
    global _local_cpu
    if cpu is None:
        yield
        return
    original_mask = _process_mask()
    try:
        _set_process_mask(1 << cpu)
        _local_cpu = cpu
        yield
    finally:
        _local_cpu = None
        _set_process_mask(original_mask)


def _warm_worker(barrier, slots, next_slot):
    global _local_cpu
    if slots:
        with next_slot.get_lock():
            cpu = slots[next_slot.value]
            next_slot.value += 1
        _set_process_mask(1 << cpu)
        _local_cpu = cpu
    _evaluate((0, 1))
    barrier.wait(timeout=60)


def _ready(_):
    return os.getpid()


def _milliseconds(started):
    return (perf_counter_ns() - started) / 1_000_000


def run(samples: int, evaluations: int, *, pin_physical: bool = False) -> dict:
    if samples < 1 or evaluations < 1:
        raise ValueError("Samples and evaluations must be positive")

    jobs = [(index, evaluations) for index in range(BODY_COUNT)]
    context = multiprocessing.get_context("spawn")
    affinity = _topology() if pin_physical else {"mode": "os_scheduler"}
    cpus = affinity.get("selected_logical_cpus", [])
    if pin_physical and len(cpus) < BODY_COUNT:
        raise RuntimeError("Eight allowed physical cores are required for --pin-physical")
    first_cpu = cpus[0] if cpus else None
    startup = {}
    timings = {"direct": [], "process_1": [], "process_8": []}
    pids = {name: {} for name in timings}
    expected = None

    with _direct_affinity(first_cpu):
        started = perf_counter_ns()
        _evaluate((0, 1))
        startup["direct"] = _milliseconds(started)

    with ExitStack() as active:
        pools = {}
        for name, workers in (("process_1", 1), ("process_8", 8)):
            started = perf_counter_ns()
            barrier = context.Barrier(workers)
            slots = cpus[:workers]
            next_slot = context.Value("i", 0) if slots else None
            pool = active.enter_context(
                ProcessPoolExecutor(
                    max_workers=workers,
                    mp_context=context,
                    initializer=_warm_worker,
                    initargs=(barrier, slots, next_slot),
                )
            )
            # The initializer barrier keeps earlier workers from running until
            # every process has loaded OCCT and evaluated its warm-up body.
            list(pool.map(_ready, range(workers), chunksize=1))
            startup[name] = _milliseconds(started)
            pools[name] = pool

        modes = tuple(timings)
        for index in range(samples):
            order = modes[index % len(modes) :] + modes[: index % len(modes)]
            for name in order:
                if name == "direct":
                    with _direct_affinity(first_cpu):
                        started = perf_counter_ns()
                        results = [_evaluate(job) for job in jobs]
                        elapsed = _milliseconds(started)
                else:
                    started = perf_counter_ns()
                    results = list(pools[name].map(_evaluate, jobs, chunksize=1))
                    elapsed = _milliseconds(started)
                timings[name].append(elapsed)
                pids[name].update((pid, cpu) for pid, cpu, _ in results)
                descriptors = [descriptor for _, _, descriptor in results]
                if expected is None:
                    expected = descriptors
                elif expected != descriptors:
                    raise RuntimeError(f"Geometry differs in {name} sample {index + 1}")

    if pin_physical:
        affinity["observed_process_affinity"] = {
            name: [{"pid": pid, "logical_cpu": cpu} for pid, cpu in sorted(values.items())]
            for name, values in pids.items()
        }
    medians = {name: median(values) for name, values in timings.items()}
    return {
        "python": platform.python_version(),
        "ocp_distribution": version("cadquery-ocp-novtk"),
        "platform": platform.platform(),
        "available_logical_cpus": os.process_cpu_count(),
        "affinity": affinity,
        "start_method": context.get_start_method(),
        "independent_bodies": BODY_COUNT,
        "evaluations_per_body": evaluations,
        "samples_per_mode": samples,
        "startup_and_warmup_ms": startup,
        "batch_ms": timings,
        "median_batch_ms": medians,
        "speedup_process_8_vs_process_1": medians["process_1"] / medians["process_8"],
        "speedup_process_8_vs_direct": medians["direct"] / medians["process_8"],
        "observed_processes_per_mode": {name: len(values) for name, values in pids.items()},
        "descriptors_match": True,
        "kernel_internal_boolean_parallelism": False,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--samples", type=int, default=7)
    parser.add_argument("--evaluations", type=int, default=4)
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--pin-physical", action="store_true", help="Pin to distinct physical cores on 64-bit Windows")
    modes.add_argument("--show-topology", action="store_true", help="List physical core slots without running CAD work")
    args = parser.parse_args()
    if args.samples < 1 or args.evaluations < 1:
        parser.error("--samples and --evaluations must be positive")
    if args.show_topology or args.pin_physical:
        try:
            topology = _topology()
        except (OSError, RuntimeError) as error:
            parser.error(str(error))
        if args.pin_physical and len(topology["selected_logical_cpus"]) < BODY_COUNT:
            parser.error("Eight allowed physical cores are required for --pin-physical")
    output = topology if args.show_topology else run(args.samples, args.evaluations, pin_physical=args.pin_physical)
    json.dump(output, sys.stdout, indent=2)
    print()


if __name__ == "__main__":
    main()
