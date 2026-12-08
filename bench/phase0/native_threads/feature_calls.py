"""Pair exact feature-stage profiles with uninstrumented batches on the same cores."""

from argparse import ArgumentParser
from contextlib import ExitStack
import json
from math import ceil
from pathlib import Path
from platform import platform, processor
from random import Random
from statistics import median
import sys
from time import perf_counter_ns
from unittest.mock import patch

from phase0 import geometry
from phase0.thread_diagnosis import _witness

from .compare import _native_run, _pin_cores, _sha, _verify_witnesses
from .followup import _batch, _full


_FEATURES = ('extrude', 'cut', 'fillet', 'measure')
_STEPS = ('copy', 'build', 'validation', 'history', 'topology')


class _Profile:
    def __init__(self):
        self.plates = []
        self.plate = None
        self.steps = None
        self.active_feature = None
        self.nested = []

    def feature(self, original, name):
        def timed(*args, **kwargs):
            if name == 'extrude':
                self.plate = {'width_mm': int(args[0])}
                self.plates.append(self.plate)
            self.steps = {step: [0, 0] for step in _STEPS}
            self.active_feature = name
            started = perf_counter_ns()
            try:
                return original(*args, **kwargs)
            finally:
                elapsed = perf_counter_ns() - started
                ungrouped = elapsed - sum(ticks for ticks, _ in self.steps.values())
                row = {'total_ms': elapsed / 1e6, 'other_ms': ungrouped / 1e6}
                for step, (ticks, count) in self.steps.items():
                    row[step + '_ms'] = ticks / 1e6
                    row[step + '_calls'] = count
                self.plate[name] = row
                self.steps = None
                self.active_feature = None
        return timed

    def step(self, original, name, enabled):
        def timed(*args, **kwargs):
            if self.steps is None or not enabled(args):
                return original(*args, **kwargs)
            self.nested.append(0)
            started = perf_counter_ns()
            try:
                return original(*args, **kwargs)
            finally:
                elapsed = perf_counter_ns() - started
                children = self.nested.pop()
                if self.nested:
                    self.nested[-1] += elapsed
                step = self.steps[name]
                step[0] += elapsed - children
                step[1] += 1
        return timed

    def instrument(self, stack):
        for name in _FEATURES:
            stack.enter_context(patch.object(geometry, name, self.feature(getattr(geometry, name), name)))

        def add(owner, name, step, enabled=lambda args: True):
            original = getattr(owner, name)
            stack.enter_context(patch.object(owner, name, self.step(original, step, enabled)))

        add(geometry, '_copy_input', 'copy')
        # Validation of the input copy stays inside the copy group in both languages.
        add(geometry, '_built_shape', 'validation', lambda args: not args[1].endswith(' input copy'))
        during_measure = lambda args: self.active_feature == 'measure'
        add(geometry.BRepCheck_Analyzer, 'IsValid', 'validation', during_measure)
        add(geometry, 'BRepCheck_Analyzer', 'validation', during_measure)
        add(geometry, '_forward', 'history')
        for name in ('_subshapes', '_contains', '_bounds'):
            add(geometry, name, 'topology')
        # Prism construction performs its build in the constructor.
        prism_type = geometry.BRepPrimAPI_MakePrism
        add(geometry, 'BRepPrimAPI_MakePrism', 'build')
        for name in ('FirstShape', 'LastShape'):
            add(prism_type, name, 'history')
        for owner in (geometry.BRepAlgoAPI_Cut, geometry.BRepFilletAPI_MakeFillet):
            add(owner, 'Build', 'build')


def _python(trials, expected, seed):
    rng = Random(seed)
    order = list(range(len(expected)))
    rows = []
    for trial in range(trials):
        rng.shuffle(order)
        first = 'profiled' if trial % 2 else 'plain'
        row = {'first': first}
        for mode in (first, 'plain' if first == 'profiled' else 'profiled'):
            profile = _Profile()
            with ExitStack() as stack:
                if mode == 'profiled':
                    profile.instrument(stack)
                start = perf_counter_ns()
                result = _batch(_full, order)
                row[mode + '_ms'] = (perf_counter_ns() - start) / 1e6
            if _witness(result) != expected:
                raise RuntimeError(f'{mode} Python profile changed the exact fixture witness')
            if mode == 'profiled':
                row['plates'] = profile.plates
        rows.append(row)
    return rows


def _spread(values):
    values = sorted(values)
    return {
        'sample_count': len(values), 'min': values[0], 'p50': median(values),
        'p95': values[ceil(.95 * len(values)) - 1], 'max': values[-1],
    }


def _checked_profile(plate, feature):
    value = plate[feature]
    required = {
        'extrude': ('build', 'validation', 'history', 'topology'),
        'cut': _STEPS, 'fillet': _STEPS, 'measure': ('validation', 'topology'),
    }[feature]
    if any(value[step + '_calls'] == 0 for step in required):
        raise RuntimeError(f'The {plate["width_mm"]} mm {feature} profile missed a required call')
    if value['other_ms'] < 0:
        raise RuntimeError('Profile records overlap or exceed the outer feature duration')
    return value


def _summarize(rows):
    samples = {feature: [_checked_profile(plate, feature) for row in rows for plate in row['plates']]
               for feature in _FEATURES}
    return {
        'plain_batch_ms': _spread(row['plain_ms'] for row in rows),
        'profiled_batch_ms': _spread(row['profiled_ms'] for row in rows),
        'paired_profiled_minus_plain_ms': _spread(row['profiled_ms'] - row['plain_ms'] for row in rows),
        'per_plate': {
            feature: {
                **{step + '_ms': _spread(value[step + '_ms'] for value in values)
                   for step in ('total', 'other', *_STEPS)},
                'build_share': sum(value['build_ms'] for value in values) / sum(value['total_ms'] for value in values),
            }
            for feature, values in samples.items()
        },
    }


def run(exe, dll_dir, rounds, trials):
    cores, mask = _pin_cores()
    expected = _witness(_batch(_full, list(range(8))))
    cases = {'python': [], 'cpp': []}
    rounds_taken = []
    library_hashes = None

    def native():
        nonlocal library_hashes
        raw, digests, hashes = _native_run(exe, dll_dir, trials, mask, flags=('--feature-calls',))
        _verify_witnesses(expected, raw, digests)
        if library_hashes is not None and library_hashes != hashes:
            raise RuntimeError('Loaded kernel hashes differ across benchmark rounds')
        library_hashes = hashes
        return raw['samples']

    for round_index in range(rounds):
        modes = ('cpp', 'python') if round_index % 2 == 0 else ('python', 'cpp')
        for mode in modes:
            samples = native() if mode == 'cpp' else _python(trials, expected, 1729 + round_index)
            for sample in samples:
                sample['round'] = round_index + 1
            cases[mode].extend(samples)
        rounds_taken.append({'round': round_index + 1, 'first': modes[0]})
    return {
        'platform': platform(), 'processor': processor(), 'python': sys.version,
        'physical_core_logical_ids': cores, 'affinity_mask': mask, 'workers': 1,
        'native_executable_sha256': _sha(exe), 'occt_dll_sha256': library_hashes,
        'baseline_witnesses': expected, 'geometry_and_reference_parity': True,
        'rounds': rounds_taken, 'samples': cases, 'summary': {mode: _summarize(rows) for mode, rows in cases.items()},
        'method': {
            'copy': 'input shape copy, copy validity check and copied reference lookup',
            'build': 'prism constructor, or cut/fillet Build callback',
            'validation': 'result shape and validity check outside the input copy',
            'history': 'named shape lookup and history forwarding, excluding topology searches',
            'topology': 'shape traversal, deduplication in subshape enumeration and bounding-box queries',
            'other': 'unattributed remainder, including timers, setup, metric queries and Python/native dispatch',
            'comparison': 'within each language plain vs profiled uses the same eight plates and order, with alternating order of arms',
        },
    }


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument('--exe', type=Path, required=True)
    parser.add_argument('--dll-dir', type=Path, required=True)
    parser.add_argument('--rounds', type=int, default=4)
    parser.add_argument('--trials', type=int, default=8)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    if args.rounds < 1 or args.trials < 1:
        parser.error('rounds and trials must be positive')
    result = run(args.exe.resolve(), args.dll_dir.resolve(), args.rounds, args.trials)
    args.output.write_text(json.dumps(result, indent=2) + '\n', encoding='utf-8')


if __name__ == '__main__':
    main()
