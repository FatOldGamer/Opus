"""Isolate the cost of exhausting a bound OCCT iterator on the eager route."""

from argparse import ArgumentParser
from contextlib import nullcontext
from itertools import permutations
import json
from pathlib import Path
from statistics import median
import sys
from time import perf_counter_ns
from unittest.mock import patch

from OCP.collections import List_TopoDS_Shape

from . import features, references
from .cpu_topology import physical_cpus, set_affinity
from .diagnose_history_cost import ROOT, _Operation, _ThreadCounter, _interval, _real_profile, _sha


def _modified_known_size(self, shape):
    values = self.collector('modified_ocp', self.operation.Modified, shape)
    return self.collector('modified_list_iteration', _read_production_members, values)


_read_production_members = references._read_modified_members


def _next_timings(one, empty, samples):
    sentinel = object()
    elapsed = {'first_next': [], 'empty_next': [], 'exhausted_next': []}
    for i in range(samples):
        iterator = iter(one)
        start = perf_counter_ns()
        value = next(iterator, sentinel)
        elapsed['first_next'].append(perf_counter_ns() - start)
        if value is sentinel:
            raise RuntimeError('The non-empty OCCT list had no first element')
        exhausted = iter(empty)
        for label, sequence in (('empty_next', exhausted), ('exhausted_next', iterator))[::(-1 if i % 2 else 1)]:
            start = perf_counter_ns()
            value = next(sequence, sentinel)
            elapsed[label].append(perf_counter_ns() - start)
            if value is not sentinel:
                raise RuntimeError('The exhausted OCCT list returned an element')
    return elapsed


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument('--module-dir', required=True, type=Path)
    parser.add_argument('--output', required=True, type=Path)
    parser.add_argument('--blocks', default=24, type=int)
    args = parser.parse_args()
    if args.blocks < 24 or args.blocks % 6 or references.uses_native_history():
        parser.error('Use at least 24 blocks in multiples of six with the eager route loaded')
    core, = physical_cpus(1)
    if set_affinity([core]) != 'process-mask':
        raise RuntimeError('Could not pin evaluation')
    counter = _ThreadCounter()
    empty, one = List_TopoDS_Shape(), List_TopoDS_Shape()
    one.Append(features.extrude(((0., 0.), (6., 0.), (6., 5.), (0., 5.)), 4.).shape)
    sys.path.insert(0, str(args.module_dir.resolve()))
    import _opus_pybind_exception_probe as probe

    orders = tuple(permutations(('first', 'last', 'last_known_size')))
    blocks, body = [], None
    for i in range(args.blocks):
        order = orders[i % len(orders)]
        controls = {}
        for arm in order:
            translators, position = probe.place_translator(arm == 'first')
            next_times = _next_timings(one, empty, 24)
            control = patch.object(_Operation, 'Modified', _modified_known_size) if arm == 'last_known_size' else nullcontext()
            with control:
                full = _real_profile(counter)
            if body is not None and full['brep_sha256'] != body:
                raise RuntimeError('The diagnostic changed the standard body')
            body = full['brep_sha256']
            controls[arm] = {'registered_translators': translators, 'probe_position': position,
                             'next_ns': next_times, 'standard_evaluation': full}
        blocks.append({'order': order, 'arms': controls})
    medians = {}
    for name in orders[0]:
        rows = [block['arms'][name] for block in blocks]
        full = [row['standard_evaluation'] for row in rows]
        metrics = {
            label + '_us': [median(row['next_ns'][label]) / 1000 for row in rows]
            for label in ('first_next', 'empty_next', 'exhausted_next')
        }
        metrics.update({
            'history_us_per_name': [row['call_ns']['full_history'] / (1000 * row['name_count']) for row in full],
            'evaluation_ms': [row['wall_ns'] / 1e6 for row in full],
            'history_ms': [row['call_ns']['full_history'] / 1e6 for row in full],
            'history_share': [row['call_ns']['full_history'] / row['wall_ns'] for row in full],
        })
        medians[name] = {metric: {'p50': median(samples), 'ci95': _interval(samples)}
                         for metric, samples in metrics.items()}
    files = [Path(__file__), Path(references.__file__), Path(features.__file__),
             ROOT / 'phase1/diagnose_history_cost.py', ROOT / 'phase1/native_history/exception_control.cpp']
    report = {'cpu': core.logical_index, 'independent_models': 1, 'paired_blocks': args.blocks,
              'summary': medians, 'blocks': blocks,
              'source_sha256': {str(file.relative_to(ROOT)): _sha(file) for file in files},
              'native_control_sha256': _sha(Path(probe.__file__))}
    with args.output.open('x', encoding='utf-8') as stream:
        json.dump(report, stream, indent=2)
        stream.write('\n')
    print(json.dumps(medians, indent=2))


if __name__ == '__main__':
    main()
