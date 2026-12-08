"""Reproduce the slow eager-history measurement and isolate process-local causes."""

from argparse import ArgumentParser
from collections import defaultdict
from ctypes import POINTER, WinDLL, WinError, byref, c_uint64, wintypes
from hashlib import sha256
import gc
import importlib
import json
import os
from pathlib import Path
from random import Random
from statistics import median
from subprocess import check_output
import sys
from time import perf_counter_ns
from unittest.mock import patch

from phase0.native_threads import reference_probe as original
from phase0.native_threads.compare import _sha
from . import features, model, references
from .cpu_topology import physical_cpus, set_affinity
from .verify_native_history import _witness


ROOT = Path(__file__).resolve().parents[1]
CONTROLS = {
    'control': {},
    'gc_disabled': {'gc': 'disabled'},
    'gc_frozen': {'gc': 'frozen'},
    'other_core': {'core': 1},
    'os_affinity': {'core': None},
    'above_normal': {'priority': 0x8000},
    'empty_capi': {'module': '_opus_capi_import_probe'},
    'empty_pybind': {'module': '_opus_pybind_import_probe'},
    'history_module': {'module': '_opus_reference_history'},
    'history_load_after': {'late_module': '_opus_reference_history'},
}


class _ThreadCounter:
    def __init__(self):
        api = WinDLL('kernel32', use_last_error=True)
        api.GetCurrentProcess.restype = api.GetCurrentThread.restype = wintypes.HANDLE
        api.SetPriorityClass.argtypes = (wintypes.HANDLE, wintypes.DWORD)
        api.SetPriorityClass.restype = wintypes.BOOL
        api.GetPriorityClass.argtypes = (wintypes.HANDLE,)
        api.GetPriorityClass.restype = wintypes.DWORD
        api.QueryThreadCycleTime.argtypes = (wintypes.HANDLE, POINTER(c_uint64))
        api.QueryThreadCycleTime.restype = wintypes.BOOL
        self.api = api
        self.process, self.thread = api.GetCurrentProcess(), api.GetCurrentThread()

    def set_priority(self, value):
        if not self.api.SetPriorityClass(self.process, value) or self.api.GetPriorityClass(self.process) != value:
            raise WinError()

    def cycles(self):
        result = c_uint64()
        if not self.api.QueryThreadCycleTime(self.thread, byref(result)):
            raise WinError()
        return result.value


class _Operation:
    def __init__(self, operation, collector):
        self.operation = operation
        self.collector = collector

    def Modified(self, shape):
        modified = self.collector('modified_ocp', self.operation.Modified, shape)
        return self.collector('modified_list_iteration', tuple, modified)

    def Generated(self, shape):
        return self.collector('generated_ocp', self.operation.Generated, shape)

    def IsDeleted(self, shape):
        return self.collector('is_deleted_ocp', self.operation.IsDeleted, shape)


def _depth_profile(action, patch_owner, counter):
    """Keep the original callback and bracket its binding calls and collection separately."""
    inherit = references.inherit_references
    counts = defaultdict(int)
    elapsed = defaultdict(int)
    names = 0
    cycles = 0

    def clock(name, func, *args):
        started = perf_counter_ns()
        result = func(*args)
        elapsed[name] += perf_counter_ns() - started
        counts[name] += 1
        return result

    def record(stage, copied, operation, shape, index, label):
        nonlocal names, cycles
        names += sum(map(len, copied.values()))
        before = counter.cycles()
        result = clock('full_history', inherit, stage, copied, _Operation(operation, clock), shape, index, label)
        cycles += counter.cycles() - before
        return result

    # The proxy already read Modified using the historical list traversal under test.
    with patch.object(patch_owner, 'inherit_references', record), patch.object(references, '_read_modified_members', tuple):
        start = perf_counter_ns()
        value = action()
        wall = perf_counter_ns() - start
    return value, {'wall_ns': wall, 'name_count': names, 'thread_cycles_in_history': cycles,
                   'call_counts': dict(counts), 'call_ns': dict(elapsed)}


def _legacy_once(width, expected=None):
    with patch.object(references, '_read_modified_members', tuple):
        stages, result = original._python_plate(width)
    signature = original._signatures(stages)
    if expected is not None and signature != expected:
        raise RuntimeError(f'The {width} mm plate geometry changed')
    features_by_name = result['features']
    total = sum(features_by_name[step]['history_ms'] for step in ('hole', 'fillet'))
    name_count = sum(features_by_name[step]['live_refs'] for step in ('hole', 'fillet'))
    if name_count != 40:
        raise RuntimeError('The microprobe changed its reference workload')
    return {'width': width, 'history_ns': round(total * 1e6), 'name_count': name_count, 'fixture': result}, signature


def _real_profile(counter):
    document = model.new_document()
    parameters = model.evaluate(document)
    evaluated, report = _depth_profile(lambda: model.evaluate(document), features, counter)
    witness = _witness(evaluated.stage)
    if _witness(parameters.stage) != witness or evaluated.measure != parameters.measure or report['name_count'] != 40:
        raise RuntimeError('The instrumented standard evaluation changed its work')
    report['brep_sha256'] = sha256(witness[0]).hexdigest()
    return report


def _child(mode, module_dir):
    settings = CONTROLS[mode]
    if '_opus_reference_history' in sys.modules or references.uses_native_history():
        raise RuntimeError('The process must be unmodified at initial import')
    cpus = physical_cpus(2)
    target = settings.get('core', 0)
    affinity = set_affinity([cpus[target]]) if target is not None else 'os-default'
    counter = _ThreadCounter()
    counter.set_priority(settings.get('priority', 0x20))
    sys.path.insert(0, str(module_dir))
    hashes = {}

    def load(name):
        module = importlib.import_module(name)
        hashes[name] = _sha(Path(module.__file__))
        if references.uses_native_history():
            raise RuntimeError('Loading a module must leave the eager callback active')

    if 'module' in settings:
        load(settings['module'])
    if settings.get('gc') == 'disabled':
        gc.disable()
    elif settings.get('gc') == 'frozen':
        gc.freeze()
    before_gc = gc.get_stats()
    cold, first = _legacy_once(41)
    raw, signatures = [], {41: first}
    for width in original.WIDTHS:
        sample, signatures[width] = _legacy_once(width, signatures.get(width))
        raw.append(sample)

    def clock_positions():
        samples = []
        for width in original.WIDTHS:
            pair, row = _depth_profile(lambda: original._python_plate(width), references, counter)
            stages, _ = pair
            if original._signatures(stages) != signatures[width] or row['name_count'] != 40:
                raise RuntimeError('Changing clock placement changed the reference work')
            samples.append({'width': width, **row})
        return samples

    inner = clock_positions()
    model_rows = [_real_profile(counter) for _ in range(2)]
    if 'late_module' in settings:
        load(settings['late_module'])
        after = [_legacy_once(width, signatures[width])[0] for width in original.WIDTHS]
        after_model = [_real_profile(counter) for _ in range(2)]
    else:
        after, after_model = [], []
    after_gc = gc.get_stats()
    return {'condition': mode, 'independent_plate_models': len(original.WIDTHS), 'independent_standard_models': 1,
            'cold_first_model': cold, 'warm': raw, 'inside_binding_profile': inner, 'standard_evaluations': model_rows,
            'warm_after_import': after, 'standard_after_import': after_model,
            'gc': {'enabled': gc.isenabled(), 'frozen_objects': gc.get_freeze_count(),
                   'collections': [b['collections'] - a['collections'] for a, b in zip(before_gc, after_gc, strict=True)]},
            'cpu': cpus[target].logical_index if target is not None else None, 'affinity': affinity,
            'priority_class': counter.api.GetPriorityClass(counter.process), 'loaded_module_sha256': hashes,
            'witnesses': signatures}


def _interval(samples):
    rng = Random(1729)
    result = sorted(median(rng.choices(samples, k=len(samples))) for _ in range(5000))
    return [result[125], result[4874]]


def _metrics(row):
    src = row['warm']
    actual = row['standard_evaluations']
    elapsed = median(item['wall_ns'] for item in actual)
    history = median(item['call_ns']['full_history'] for item in actual)
    return {
        'cold_history_us_per_name': row['cold_first_model']['history_ns'] / 40_000,
        'warm_history_us_per_name': median(item['history_ns'] / 40_000 for item in src),
        'nested_history_us_per_name':
            median(item['call_ns']['full_history'] / 40_000 for item in row['inside_binding_profile']),
        'modified_iteration_us_per_name':
            median(item['call_ns']['modified_list_iteration'] / 40_000 for item in row['inside_binding_profile']),
        'thread_cycles_per_name':
            median(item['thread_cycles_in_history'] / 40 for item in row['inside_binding_profile']),
        'evaluation_ms': elapsed / 1e6, 'evaluation_history_ms': history / 1e6,
        'history_fraction_of_evaluation': history / elapsed,
    }


def _run(args):
    blocks, evidence = [], None
    order = tuple(CONTROLS)
    env = {key: value for key, value in os.environ.items() if key != 'PYTHONPATH'}
    for number in range(args.blocks):
        shift = number % len(order)
        sequence = order[shift:] + order[:shift]
        arms = {}
        for name in sequence:
            raw = check_output([sys.executable, '-B', '-m', __spec__.name, 'child', '--condition', name,
                                '--module-dir', str(args.module_dir)], cwd=ROOT, env=env)
            trial = json.loads(raw)
            if evidence is not None and trial['witnesses'] != evidence:
                raise RuntimeError(f'Geometry or references differ in {name}')
            evidence = trial['witnesses']
            arms[name] = trial
        blocks.append({'block': number + 1, 'order': sequence, 'arms': arms})
        print(f'Historiemeting {number + 1}/{args.blocks}', flush=True)
    summaries = {}
    for name in order:
        values = [_metrics(block['arms'][name]) for block in blocks]
        control = [_metrics(block['arms']['control']) for block in blocks]
        summaries[name] = {
            key: {'p50': median(value[key] for value in values),
                  'paired_delta': median(delta := [v[key] - ref[key] for v, ref in zip(values, control, strict=True)]),
                  'paired_delta_ci95': _interval(delta)}
            for key in values[0]}
    rel = [_metrics(block['arms']['history_load_after']) for block in blocks]
    after = [median(row['history_ns'] / 40_000 for row in block['arms']['history_load_after']['warm_after_import'])
             for block in blocks]
    delta = [current - row['warm_history_us_per_name'] for current, row in zip(after, rel, strict=True)]
    files = (Path(__file__), ROOT / 'phase1/features.py', ROOT / 'phase1/references.py', ROOT / 'phase1/model.py',
             ROOT / 'phase0/native_threads/reference_probe.py', ROOT / 'phase1/native_history/history.cpp',
             ROOT / 'phase1/native_history/import_control.cpp')
    return {'independent_micro_models': len(original.WIDTHS), 'independent_standard_models': 1, 'blocks': blocks,
            'summary': summaries, 'late_import_p50_us_per_name': median(after),
            'late_import_paired_delta_us': median(delta), 'late_import_paired_delta_ci95': _interval(delta),
            'source_sha256': {str(file.relative_to(ROOT)): _sha(file) for file in files}}


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument('command', choices=('run', 'child'))
    parser.add_argument('--condition', choices=tuple(CONTROLS))
    parser.add_argument('--module-dir', required=True, type=Path)
    parser.add_argument('--blocks', default=6, type=int)
    parser.add_argument('--output', type=Path)
    args = parser.parse_args()
    args.module_dir = args.module_dir.resolve()
    if args.command == 'child':
        print(json.dumps(_child(args.condition, args.module_dir), allow_nan=False))
    else:
        if args.blocks < 2 or args.output is None or args.output.exists():
            parser.error('Choose at least two fresh-process blocks and a new output file')
        data = _run(args)
        with args.output.open('x', encoding='utf-8') as stream:
            json.dump(data, stream, indent=2, allow_nan=False)
            stream.write('\n')


if __name__ == '__main__':
    main()
