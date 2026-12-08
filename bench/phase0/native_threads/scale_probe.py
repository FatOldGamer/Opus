"""Pair serial, threaded and native-process execution of the same OCCT bodies."""

from argparse import ArgumentParser
from contextlib import ExitStack, contextmanager
import ctypes
from ctypes import wintypes
import json
import os
from pathlib import Path
from platform import platform, processor
from random import Random
from statistics import median
from subprocess import PIPE, Popen
import sys
from tempfile import TemporaryDirectory
from uuid import uuid4

from .compare import _pin_cores, _python_module_path, _sha
from .pool_probe import _p95, _paired_ratio


ROOT = Path(__file__).resolve().parents[2]
WIDTHS = tuple(range(41, 49))
ARMS = ("one", "fresh_threads", "persistent_threads", "processes")
FEATURES = ("extrude", "cut", "fillet", "measure")
PHASES = ("copy", "build", "validation", "history", "topology", "other")
ENDPOINTS = ("exact_window_ms", "executor_ms", "request_to_receipts_ms")


def _require(condition, message):
    if not condition:
        raise RuntimeError(message)


@contextmanager
def _worker(exe, arguments, env):
    worker = Popen([str(exe), *arguments], stdin=PIPE, stdout=PIPE, text=True, encoding="utf-8", bufsize=1, env=env)
    try:
        yield worker
        _send(worker, "stop")
        _require(worker.wait(timeout=10) == 0, "A native worker returned an error")
    finally:
        if worker.poll() is None:
            worker.kill()
            worker.wait()
        worker.stdin.close()
        worker.stdout.close()


def _send(worker, command):
    worker.stdin.write(command + "\n")
    worker.stdin.flush()


def _read(worker):
    line = worker.stdout.readline()
    _require(bool(line), f"Native worker stopped before publishing an exact receipt ({worker.poll()})")
    return json.loads(line)


class Event:
    def __init__(self):
        windows = ctypes.WinDLL("kernel32", use_last_error=True)
        bindings = {"CreateEventW": ([ctypes.c_void_p, wintypes.BOOL, wintypes.BOOL, wintypes.LPCWSTR], wintypes.HANDLE),
                    "ResetEvent": ([wintypes.HANDLE], wintypes.BOOL), "SetEvent": ([wintypes.HANDLE], wintypes.BOOL),
                    "CloseHandle": ([wintypes.HANDLE], wintypes.BOOL),
                    "QueryPerformanceCounter": ([ctypes.POINTER(ctypes.c_int64)], wintypes.BOOL)}
        for name, (arguments, result) in bindings.items():
            function = getattr(windows, name)
            function.argtypes, function.restype = arguments, result
        self.windows = windows
        self.name = f"Local\\OpusScale-{uuid4().hex}"
        self.handle = windows.CreateEventW(None, True, False, self.name)
        if not self.handle:
            raise ctypes.WinError(ctypes.get_last_error())

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.windows.CloseHandle(self.handle)

    def reset(self):
        if not self.windows.ResetEvent(self.handle):
            raise ctypes.WinError(ctypes.get_last_error())

    def release(self):
        if not self.windows.SetEvent(self.handle):
            raise ctypes.WinError(ctypes.get_last_error())

    def now(self):
        counter = ctypes.c_int64()
        if not self.windows.QueryPerformanceCounter(ctypes.byref(counter)):
            raise ctypes.WinError(ctypes.get_last_error())
        return counter.value


def _verify_baseline(receipt, directory, mask, expected_geometry, expected_witnesses=None):
    _require(receipt["allocator"]["name"] == "ucrt" and receipt["windows_affinity_mask"] == mask,
             "The native actor did not use the requested logical CPU set and UCRT")
    actual = {str(width): {label: _sha(directory / f"{width}{suffix}.brep")
                           for label, suffix in (("body", ""), ("face", "-face"), ("edge", "-edge"))}
              for width in WIDTHS}
    _require(actual == expected_geometry, "Body or named member bytes differ from the previous pool fixture")
    if expected_witnesses is not None:
        _require(receipt["witnesses"] == expected_witnesses, "Native actor history or geometry witnesses differ")


def _assemble(rows, release, completed, began, received, expected, profiled, tick_ms):
    lanes = [lane for row in rows for lane in row["lanes"]]
    _require(all(row["process_cycles"] > 0 for row in rows), "A process lacks exact cycle data")
    _require([(lane["core"], [job["width_mm"] for job in lane["jobs"]]) for lane in lanes] == expected,
             "A worker changed the scheduled body/physical-core assignment")
    begins = [lane["begin_qpc"] for lane in lanes]
    ends = [lane["end_qpc"] for lane in lanes]
    _require(began <= release <= min(begins) <= max(ends) <= completed <= received,
             "A native result lies outside its common QPC interval")
    for lane in lanes:
        _require(lane["begin_qpc"] < lane["end_qpc"] and lane["thread_cycles"] > 0, "A worker lacks exact timings")
        for job in lane["jobs"]:
            _require(("features" in job) == profiled, "Feature instrumentation changed between paired arms")
    return {"exact_window_ms": (max(ends) - min(begins)) * tick_ms,
            "executor_ms": (completed - release) * tick_ms,
            "request_to_receipts_ms": (received - began) * tick_ms,
            "dispatch_ms": (min(begins) - release) * tick_ms,
            "start_spread_ms": (max(begins) - min(begins)) * tick_ms,
            "process_cycles": sum(row["process_cycles"] for row in rows),
            "worker_cycles": sum(lane["thread_cycles"] for lane in lanes), "native_receipts": rows}


def _thread_run(driver, gate, mode, order, cores, profiled, tick_ms):
    flag = int(profiled)
    begin = gate.now()
    _send(driver, f"{mode.split('_')[0]} {flag} " + " ".join(map(str, order)))
    row = _read(driver)
    end = gate.now()
    expected = [(cores[0], order)] if mode == "one" else [(cpu, [body]) for cpu, body in zip(cores, order, strict=True)]
    return _assemble([row], row["offered_qpc"], row["completed_qpc"], begin, end, expected, profiled, tick_ms)


def _process_run(workers, gate, order, cores, profiled, tick_ms):
    gate.reset()
    begin = gate.now()
    for worker, width in zip(workers, order, strict=True):
        _send(worker, f"{int(profiled)} {width}")
    for worker in workers:
        _require(_read(worker)["waiting"], "A native lane was unavailable before event release")
    release = gate.now()
    gate.release()
    rows = [_read(worker) for worker in workers]
    received = gate.now()
    expected = [(cpu, [width]) for cpu, width in zip(cores, order, strict=True)]
    return _assemble(rows, release, max(row["completed_qpc"] for row in rows), begin, received,
                     expected, profiled, tick_ms)


def _distribution(values):
    return {"p50": median(values), "p95": _p95(values), "min": min(values), "max": max(values)}


def _paired(series, before, after):
    return {field: _paired_ratio([row[before][field] for row in series], [row[after][field] for row in series])
            for field in ("cycles", "wall_ms")}


def _phase_values(row, feature_name, phase):
    total = dict.fromkeys(("wall_ms", "cycles", "calls"), 0)
    for item in row["native_receipts"]:
        for lane in item["lanes"]:
            for job in lane["jobs"]:
                feature = job["features"][feature_name]
                if phase == "other":
                    total["wall_ms"] += feature["total_ms"] - sum(item["wall_ms"] for item in feature["phases"].values())
                    total["cycles"] += feature["total_cycles"] - sum(item["cycles"] for item in feature["phases"].values())
                else:
                    for kind in total:
                        total[kind] += feature["phases"][phase][kind]
    return total


def _phase_summary(blocks):
    result = {}
    for name in FEATURES:
        values = {}
        for phase in PHASES:
            rows = [{mode: _phase_values(block["profiled"][mode], name, phase) for mode in ARMS}
                    for block in blocks]
            counts = {row[mode]["calls"] for row in rows for mode in ARMS}
            _require(len(counts) == 1, f"Native {name}/{phase} called the kernel a different number of times")
            if phase != "other" and counts == {0}:
                continue
            values[phase] = {"calls_per_batch": counts.pop(),
                             "arms": {mode: {unit: _distribution([row[mode][unit] for row in rows])
                                            for unit in ("cycles", "wall_ms")} for mode in ARMS},
                             "persistent_over_one": _paired(rows, "persistent_threads", "one"),
                             "threads_over_processes": _paired(rows, "persistent_threads", "processes")}
        result[name] = values
    return result


def _summarize(blocks):
    result = {}
    for mode in ARMS:
        ordinary = [block["plain"][mode] for block in blocks]
        profiled = [block["profiled"][mode] for block in blocks]
        result[mode] = {field: _distribution([sample[field] for sample in ordinary])
                        for field in (*ENDPOINTS, "dispatch_ms", "start_spread_ms", "process_cycles", "worker_cycles")}
        result[mode]["speedup_over_one"] = {field: _paired_ratio(
            [block["plain"]["one"][field] for block in blocks], [row[field] for row in ordinary])
            for field in ENDPOINTS}
        result[mode]["profiled_over_plain_exact_window"] = _paired_ratio(
            [row["exact_window_ms"] for row in profiled], [row["exact_window_ms"] for row in ordinary])
        result[mode]["worker_cycles_over_one"] = _paired_ratio(
            [row["worker_cycles"] for row in ordinary], [block["plain"]["one"]["worker_cycles"] for block in blocks])
    return {"plain": result, "phases": _phase_summary(blocks),
            "plain_persistent_threads_over_processes": {field: _paired_ratio(
                [block["plain"]["persistent_threads"][field] for block in blocks],
                [block["plain"]["processes"][field] for block in blocks])
                for field in (*ENDPOINTS, "worker_cycles")}}


def run(exe, dll_dir, historical_path, repetitions):
    cores, mask = _pin_cores()
    env = {**os.environ, "PATH": str(dll_dir) + os.pathsep + os.environ["PATH"], "MIMALLOC_DISABLE_REDIRECT": "1"}
    historical = json.loads(historical_path.read_text(encoding="utf-8"))
    expected = {str(width): historical["geometry_sha256"][str(width)] for width in WIDTHS}
    with TemporaryDirectory(prefix="opus-scale-") as directory, Event() as gate, ExitStack() as stack:
        directory = Path(directory)
        driver = stack.enter_context(_worker(exe, ["--scale-thread-probe", str(directory / "thread"),
                                                   *map(str, cores)], env))
        shared = _read(driver)
        dlls = {}
        for library in shared["occt_dlls"]:
            path = Path(library)
            _require(path.parent.samefile(dll_dir) and path.samefile(_python_module_path(path.name)),
                     f"Native actor used a different OCCT build for {path.name}")
            dlls[path.name] = _sha(path)
        _require(dlls == historical["shared_occt_dlls_sha256"], "Current OCCT build differs from the original pool run")
        _verify_baseline(shared, directory / "thread", mask, expected)
        workers = []
        for index, cpu in enumerate(cores):
            location = directory / str(index)
            actor = stack.enter_context(_worker(exe, ["--scale-process-lane", str(location), gate.name, str(cpu)], env))
            receipt = _read(actor)
            _require(receipt["qpc_frequency"] == shared["qpc_frequency"]
                     and receipt["occt_dlls"] == shared["occt_dlls"],
                     "A process cannot be paired on a different counter or set of loaded kernel binaries")
            _verify_baseline(receipt, location, 1 << cpu, expected, shared["witnesses"])
            workers.append(actor)
        pids = {"thread_driver": driver.pid, "process_lanes": [worker.pid for worker in workers]}
        _require(len(set(pids["process_lanes"])) == len(cores) and driver.pid not in pids["process_lanes"],
                 "Eight independent native processes are required")
        tick_ms = 1000 / shared["qpc_frequency"]

        def action(mode, order, profiled):
            if mode == "processes":
                return _process_run(workers, gate, order, cores, profiled, tick_ms)
            return _thread_run(driver, gate, mode, order, cores, profiled, tick_ms)

        for state in (False, True):
            for mode in ARMS:
                action(mode, list(WIDTHS), state)
        samples, random = [], Random(1729)
        for block in range(1, repetitions + 1):
            order = random.sample(WIDTHS, len(WIDTHS))
            sequence = [(mode, state) for mode in ARMS for state in (False, True)]
            random.shuffle(sequence)
            sample = {"block": block, "body_order": order, "sequence": sequence, "plain": {}, "profiled": {}}
            for mode, profiled in sequence:
                sample["profiled" if profiled else "plain"][mode] = action(mode, order, profiled)
            samples.append(sample)

    ref_names = sorted(shared["witnesses"][0]["measurement"]["references"])
    _require(all(sorted(witness["measurement"]["references"]) == ref_names for witness in shared["witnesses"]),
             "The historical body IDs did not retain the same references")
    return {"protocol": {"unique_bodies": len(WIDTHS), "widths_mm": WIDTHS, "named_references": ref_names,
                         "overlap_mode": "one active arm at a time",
                         "seed": 1729, "paired_blocks": repetitions,
                         "same_body_and_named_references": "serial baseline from previous pool run, "
                                                          "all actual native receipts rechecked after the timer",
                         "profile": "separate paired profiles; exclusive named phases per native thread",
                         "exact_window": "Windows common QPC, earliest lane begins through final lane exact",
                         "executor": "thread dispatch through join/return; process shared release through final exact worker",
                         "receipt": "Python command/synchronization plus native work, validation and receipt transport"},
            "host": {"platform": platform(), "processor": processor(), "physical_cpu_ids": cores,
                     "affinity_mask": mask, "qpc_frequency": shared["qpc_frequency"]},
            "native_executable_sha256": _sha(exe), "occt_dll_sha256": dlls,
            "native_process_ids": pids,
            "source_sha256": {file: _sha(ROOT / file) for file in ("phase0/native_threads/main.cpp",
                               "phase0/native_threads/pool_probe.hpp", "phase0/native_threads/scale_probe.hpp",
                               "phase0/native_threads/scale_probe.py", "phase0/native_threads/CMakeLists.txt",
                               "phase0/native_threads/allocator_probe.hpp")},
            "prior_geometry_sha256": _sha(historical_path), "geometry_sha256": expected,
            "baseline_witnesses": shared["witnesses"], "summary": _summarize(samples), "blocks": samples}


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("executable", type=Path)
    parser.add_argument("--dll-dir", type=Path, default=Path(sys.prefix) / "Lib/site-packages/cadquery_ocp_novtk.libs")
    parser.add_argument("--historical", type=Path, default=ROOT / "phase0/worker-pool-results.json")
    parser.add_argument("--blocks", type=int, default=32)
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    if (args.blocks < 1 or args.output.exists() or not args.executable.is_file()
            or not args.historical.is_file() or not args.dll_dir.is_dir()):
        parser.error("Use a positive block count, existing executable/DLLs/evidence and a fresh output")
    report = run(args.executable.resolve(), args.dll_dir.resolve(), args.historical.resolve(), args.blocks)
    with args.output.open("x", encoding="utf-8") as file:
        json.dump(report, file, indent=2, allow_nan=False)
        file.write("\n")
    print(json.dumps({arm: row["exact_window_ms"] for arm, row in report["summary"]["plain"].items()}, indent=2))


if __name__ == "__main__":
    main()
