"""Probe thread progress around the actual phase-0 OCP calls and repeat the timed batch."""

import argparse
import ctypes
from hashlib import sha256
from io import BytesIO
import json
from random import Random
from statistics import median
import sys
from threading import Event, Thread
from time import perf_counter_ns, process_time_ns
from unittest.mock import patch

from OCP.BRepTools import BRepTools

from . import geometry, model


WIDTHS = tuple(float(width) for width in range(41, 49))
SWITCH_INTERVAL = 2.0


def _witness(batch):
    result = []
    for candidate in batch:
        shape = candidate._stages['fillet'][1].shape
        stream = BytesIO()
        BRepTools.Write_s(shape, stream)
        data = stream.getvalue()
        if not data:
            raise RuntimeError('The final body did not serialize')
        result.append({'width_mm': candidate.params.width, 'brep_sha256': sha256(data).hexdigest(),
                       'measurement': candidate.measure, 'reference_history': candidate.ancestry})
    return result


def _observe(operation):
    ready, start = Event(), Event()
    stamps = []

    def observe():
        ready.set()
        start.wait()
        stamps.append(perf_counter_ns())

    thread = Thread(target=observe)
    thread.start()
    ready.wait()
    try:
        start.set()
        entered = perf_counter_ns()
        result = operation()
        returned = perf_counter_ns()
    finally:
        thread.join()
    sampled = stamps[0]
    return result, {'duration_ms': (returned - entered) / 1e6,
                    'observer_ms_from_entry': (sampled - entered) / 1e6,
                    'python_observer_ran_inside': entered < sampled < returned}


def _probes(expected):
    if sys.platform != 'win32' or not sys._is_gil_enabled():
        raise RuntimeError('This probe requires normally GIL-enabled CPython on Windows')

    # WinDLL releases the GIL for a foreign call; PyDLL retains it. Both
    # controls wrap the same Win32 function on the same host as OCP.
    releases = ctypes.WinDLL('kernel32').Sleep
    retains = ctypes.PyDLL('kernel32').Sleep
    for sleep in (releases, retains):
        sleep.argtypes, sleep.restype = (ctypes.c_uint32,), None
    rows = {name: [] for name in ('released_control', 'retained_control', 'cut_build', 'fillet_build')}

    def monitored(operation, name):
        native = operation.Build

        def build(self, *args, **kwargs):
            result, sample = _observe(lambda: native(self, *args, **kwargs))
            rows[name].append(sample)
            return result

        return patch.object(operation, 'Build', build)

    original = sys.getswitchinterval()
    try:
        sys.setswitchinterval(SWITCH_INTERVAL)
        for _ in WIDTHS:
            rows['released_control'].append(_observe(lambda: releases(20))[1])
            rows['retained_control'].append(_observe(lambda: retains(20))[1])
        with (monitored(geometry.BRepAlgoAPI_Cut, 'cut_build'),
              monitored(geometry.BRepFilletAPI_MakeFillet, 'fillet_build')):
            actual = _witness(model.evaluate_batch(WIDTHS, 1))
    finally:
        sys.setswitchinterval(original)
    if expected != actual or any(len(samples) != len(WIDTHS) for samples in rows.values()):
        raise RuntimeError('The observation changed the exact workload or missed a call')
    if (not all(row['python_observer_ran_inside'] for row in rows['released_control'])
            or any(row['python_observer_ran_inside'] for row in rows['retained_control'])):
        raise RuntimeError('The active control experiment could not distinguish the GIL states')
    return {name: {'inside_count': sum(row['python_observer_ran_inside'] for row in samples),
                   'calls': len(samples), 'samples': samples} for name, samples in rows.items()}


def run(trials, worker_modes=(1, 8)):
    if trials < 1:
        raise ValueError('Use at least one measured batch per mode')
    expected = _witness(model.evaluate_batch(WIDTHS, 1))
    for workers in worker_modes:
        if _witness(model.evaluate_batch(WIDTHS, workers)) != expected:
            raise RuntimeError('Initial serial and threaded output did not match')
    rng = Random(1729)
    rows = {workers: [] for workers in worker_modes}
    for trial in range(trials):
        seed = rng.randrange(2**32)
        offset = trial % len(worker_modes)
        for workers in (*worker_modes[offset:], *worker_modes[:offset]):
            start_cpu, start_wall = process_time_ns(), perf_counter_ns()
            batch = model.evaluate_batch(WIDTHS, workers, seed)
            elapsed_wall = perf_counter_ns() - start_wall
            elapsed_cpu = process_time_ns() - start_cpu
            if _witness(batch) != expected:
                raise RuntimeError(f'Exact B-rep or reference witness differed in trial {trial + 1}')
            rows[workers].append({'wall_ms': elapsed_wall / 1e6, 'process_cpu_ms': elapsed_cpu / 1e6,
                                  'process_cpu_per_wall': elapsed_cpu / elapsed_wall})
    p50 = {str(workers): median(row['wall_ms'] for row in timings) for workers, timings in rows.items()}
    return {'kernel': model.kernel_identity(), 'widths_mm': WIDTHS, 'trials_per_mode': trials,
            'speedup_8_vs_1': p50['1'] / p50['8'], 'median_wall_ms': p50,
            'python_process_effective_cpu_cores_p50': {
                str(workers): median(row['process_cpu_per_wall'] for row in timings)
                for workers, timings in rows.items()},
            'batch_samples': rows, 'brep_and_reference_parity': True, 'witnesses': expected,
            'observer_python_switch_interval_s': SWITCH_INTERVAL, 'gil_probes': _probes(expected)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--trials', type=int, default=9)
    args = parser.parse_args()
    json.dump(run(args.trials), sys.stdout, ensure_ascii=False, indent=2, allow_nan=False)
    print()


if __name__ == '__main__':
    main()
